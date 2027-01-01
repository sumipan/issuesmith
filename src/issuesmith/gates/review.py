"""LLM review gate for requires evaluation (#4986).

When ``steps.<id>.tier`` is ``pr_diff``, diff lines and unchecked AC count select
the review engine tier; otherwise the engine tier is ``None``.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Mapping

from ghdag.forge import get_forge

from issuesmith.config import ReviewConfig, TierConfig, get_config
from issuesmith.gate_registry import Violation
from issuesmith.gate_rules.ac_complete_rules import get_unchecked_count
from issuesmith.gates import (
    GateBuildContext,
    GateBuildError,
    review_model_unavailable_rule_id,
)

if TYPE_CHECKING:
    from issuesmith.engine import GuardedRun
from issuesmith.pr_scope import DIFF_LINES_FALLBACK
from issuesmith.step_tier import pr_diff_tier

_DIFF_TIMEOUT_SEC = 30
_REVERT_DIFF_MAX_LINES = 200


@dataclass(frozen=True)
class ReviewRevert:
    """Snapshot of a branch revert performed after review mutated the worktree."""

    pre: str
    post: str
    verdict: Literal["pass", "fail"]
    remote_reverted: bool


def previous_findings(violations: Iterable[Violation], step_id: str) -> str:
    """Format prior review findings for the review template (exact ``review.<step_id>`` only)."""
    target = f"review.{step_id}"
    lines = [f"- {v.message}" for v in violations if v.rule_id == target]
    return "\n".join(lines)


def _git_run(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
        timeout=_DIFF_TIMEOUT_SEC,
    )


def _tracked_dirty(worktree: Path) -> bool:
    proc = _git_run(worktree, "status", "--porcelain", "--untracked-files=no")
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _head_sha(worktree: Path) -> str | None:
    proc = _git_run(worktree, "rev-parse", "HEAD")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _snapshot(worktree: Path) -> tuple[str | None, str | None]:
    """Return (pre-HEAD, skip_reason). skip_reason is set when the check is skipped."""
    if _tracked_dirty(worktree):
        return None, "worktree has uncommitted tracked changes"
    pre = _head_sha(worktree)
    if pre is None:
        return None, "HEAD is not available"
    return pre, None


def _changed(worktree: Path, pre: str) -> bool:
    head = _head_sha(worktree)
    if head is None:
        return True
    if head != pre:
        return True
    return _tracked_dirty(worktree)


def _truncate_diff(text: str) -> str:
    lines = text.splitlines()
    if len(lines) <= _REVERT_DIFF_MAX_LINES:
        return text.rstrip("\n")
    truncated = "\n".join(lines[:_REVERT_DIFF_MAX_LINES])
    return f"{truncated}\n... (truncated)"


def _revert(
    worktree: Path, pre: str, branch: str
) -> tuple[str, str, bool, str | None, str]:
    """Revert worktree to *pre*; return diff, post HEAD, remote flag, error, shortstat."""
    post = _head_sha(worktree) or pre
    diff_proc = _git_run(worktree, "diff", pre)
    shortstat_proc = _git_run(worktree, "diff", "--shortstat", pre)
    shortstat = (
        shortstat_proc.stdout.strip()
        if shortstat_proc.returncode == 0
        else ""
    )
    diff_text = _truncate_diff(diff_proc.stdout if diff_proc.returncode == 0 else "")

    reset_proc = _git_run(worktree, "reset", "--hard", pre)
    if reset_proc.returncode != 0:
        reason = (reset_proc.stderr or reset_proc.stdout or "git reset --hard failed").strip()
        return diff_text, post, False, reason, shortstat

    remote_reverted = False
    remote_err: str | None = None
    branch = (branch or "").strip()
    if branch and post != pre:
        remote_proc = _git_run(worktree, "ls-remote", "origin", f"refs/heads/{branch}")
        if remote_proc.returncode != 0:
            remote_err = (remote_proc.stderr or "git ls-remote failed").strip()
        else:
            remote_sha = ""
            for line in remote_proc.stdout.splitlines():
                parts = line.split()
                if parts:
                    remote_sha = parts[0]
                    break
            if remote_sha and remote_sha not in (pre, ""):
                if remote_sha == post:
                    push_proc = _git_run(
                        worktree,
                        "push",
                        f"--force-with-lease=refs/heads/{branch}:{post}",
                        "origin",
                        f"{pre}:refs/heads/{branch}",
                    )
                    if push_proc.returncode == 0:
                        remote_reverted = True
                    else:
                        remote_err = (
                            push_proc.stderr or push_proc.stdout or "git push failed"
                        ).strip()
                else:
                    remote_err = (
                        f"remote refs/heads/{branch} at {remote_sha[:7]}, "
                        f"expected review post {post[:7]}"
                    )

    return diff_text, post, remote_reverted, remote_err, shortstat


def _branch_change_violation(step_id: str, diff_text: str) -> Violation:
    message = (
        "review passed but changed the branch; the change was reverted. "
        "Apply it in repair if it is correct:\n"
        f"{diff_text}"
    )
    return Violation(
        rule_id=f"review.{step_id}",
        severity="fail",
        message=message,
        location=None,
        auto_fixable=False,
        fix_hint=message,
    )


def _revert_failed_violation(step_id: str, reason: str) -> Violation:
    return Violation(
        rule_id=f"review.{step_id}.revert_failed",
        severity="fail",
        message=reason,
        location=None,
        auto_fixable=False,
        fix_hint=reason,
    )


def _check_acceptance_criteria(body: str) -> str:
    """Check AC-section boxes in *body*; leave text outside that section unchanged."""
    heading = get_config().sections["acceptance_criteria"]
    match = re.search(
        rf"^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##|\Z)",
        body,
        re.MULTILINE | re.DOTALL,
    )
    if not match:
        return body
    section = match.group(1)
    new_section = re.sub(
        r"^(\s*-\s+)\[ \]",
        r"\1[x]",
        section,
        flags=re.MULTILINE,
    )
    start, end = match.span(1)
    return body[:start] + new_section + body[end:]


def _write_failed_violation(step_id: str, reason: str) -> Violation:
    message = (
        "review passed but could not write the result to the Issue: "
        f"{reason}"
    )
    return Violation(
        rule_id=f"review.{step_id}.write_failed",
        severity="fail",
        message=message,
        location=None,
        auto_fixable=False,
        fix_hint=message,
    )


def _parse_issue_number(variables: Mapping[str, str]) -> int | None:
    raw = variables.get("issue_number")
    if raw is None or raw == "":
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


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
        self.reverted: ReviewRevert | None = None

    def check(self, body: str, labels: list[str]) -> list[Violation]:
        from issuesmith.engine import run_guarded_result

        self.reverted = None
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
        pre, skip_reason = _snapshot(self._worktree_path)
        if pre is None and skip_reason:
            print(
                f"[issuesmith-review] step={self._step_id} "
                f"branch-change check skipped: {skip_reason}",
                file=sys.stderr,
            )
        branch = str(merged.get("branch", "") or "")
        rc = 0
        try:
            run = run_guarded_result(
                self._review_cfg.role,
                str(template_dir / self._review_cfg.template),
                variables,
                [self._review_cfg.success_status],
                self._review_cfg.failure_status,
                cwd=str(self._worktree_path),
                tier=engine_tier,
            )
            rc = run.returncode
        except BaseException:
            if pre is not None and _changed(self._worktree_path, pre):
                detail = "revert failed: unknown error"
                try:
                    _, _, _, err, shortstat = _revert(
                        self._worktree_path, pre, branch
                    )
                    if err:
                        detail = f"revert failed: {err}"
                    else:
                        detail = f"reverted to {pre}: {shortstat}"
                except BaseException as revert_exc:
                    detail = f"revert failed: {revert_exc}"
                print(
                    f"[issuesmith-review] step={self._step_id} "
                    f"review changed the branch before retry; {detail}",
                    file=sys.stderr,
                )
            raise

        if pre is not None and _changed(self._worktree_path, pre):
            diff_text, post, remote_reverted, remote_err, shortstat = _revert(
                self._worktree_path, pre, branch
            )
            print(
                f"[issuesmith-review] step={self._step_id} review changed the "
                f"branch; reverted to {pre}: {shortstat}",
                file=sys.stderr,
            )
            verdict: Literal["pass", "fail"] = "pass" if rc == 0 else "fail"
            self.reverted = ReviewRevert(
                pre=pre,
                post=post,
                verdict=verdict,
                remote_reverted=remote_reverted,
            )
            extra: list[Violation] = []
            if remote_err:
                extra.append(_revert_failed_violation(self._step_id, remote_err))
            if rc == 0:
                violations = [_branch_change_violation(self._step_id, diff_text)]
                violations.extend(extra)
                return violations
            violations = self._failure_violations(run, engine_tier)
            violations.extend(extra)
            return violations

        if rc == 0:
            return self._record_pass()
        return self._failure_violations(run, engine_tier)

    def _failure_violations(
        self, run: GuardedRun, tier: str | None
    ) -> list[Violation]:
        if run.model_unavailable:
            return [self._model_unavailable_violation(run, tier)]
        block_violations = _violations_from_reply_block(run.stdout, self._step_id)
        if block_violations is not None:
            return block_violations
        return [_engine_error_violation(run.returncode, run.stdout, self._step_id)]

    def _model_unavailable_violation(
        self, run: GuardedRun, tier: str | None
    ) -> Violation:
        from issuesmith.engine import resolve

        role = self._review_cfg.role
        selection = resolve(role, tier)
        engine = run.engine or selection.engine
        model = run.model or selection.model
        setting = f"engines.{role}.{tier}" if tier else f"engines.{role}"
        detail = (
            f"review engine {engine} refused model {model} "
            f"(model not available); set an available model in {setting} "
            f"and resume from {self._step_id}"
        )
        return Violation(
            rule_id=review_model_unavailable_rule_id(self._step_id),
            severity="fail",
            message=detail,
            location=None,
            auto_fixable=False,
            fix_hint=detail,
        )

    def _record_pass(self) -> list[Violation]:
        issue_num = _parse_issue_number(self._variables)
        if issue_num is None:
            return [
                _write_failed_violation(
                    self._step_id, "issue_number is missing"
                )
            ]
        try:
            forge = get_forge()
            data = forge.issue_get(issue_num, fields=["body"])
            fresh_body = str(data.get("body") or "")
            if get_unchecked_count(fresh_body) >= 1:
                forge.issue_update(
                    issue_num, body=_check_acceptance_criteria(fresh_body)
                )
            previous = str(self._variables.get("previous_findings") or "")
            if previous:
                comment = get_config().language.message(
                    "review.passed_rereview",
                    step=self._step_id,
                    findings=previous,
                )
            else:
                comment = get_config().language.message(
                    "review.passed", step=self._step_id
                )
            forge.issue_comment(issue_num, comment)
        except Exception as exc:
            return [_write_failed_violation(self._step_id, str(exc))]
        return []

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


class _UnreadableReply(Exception):
    """A problems item that cannot be read literally."""


def _engine_error_block_violation(step_id: str, detail: str) -> Violation:
    return Violation(
        rule_id=f"review.{step_id}.engine_error",
        severity="fail",
        message=detail,
        location=None,
        auto_fixable=False,
        fix_hint=detail,
    )


def _violations_from_reply_block(
    stdout: str, step_id: str
) -> list[Violation] | None:
    """Map a failed reply block's problems to violations; None when no failed reply block."""
    from ghdag.dag import ReplyBlockError, split_reply_block

    from issuesmith import engine as engine_module

    reply = engine_module._literal_reply_problems(stdout)
    try:
        if reply.unreadable:
            raise _UnreadableReply(reply.unreadable)
        _, block = split_reply_block(reply.text)
    except _UnreadableReply as exc:
        detail = f"review reply block invalid: {exc}"
        return [_engine_error_block_violation(step_id, detail)]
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
