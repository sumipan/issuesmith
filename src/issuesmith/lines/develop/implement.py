"""Run the implementation LLM for the reference develop line."""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from string import Template

from issuesmith.andon import redesign_options
from issuesmith.context_hook import parse_issue_metadata, parse_repairs_tests
from issuesmith.errors import InvalidValueError
from issuesmith.config import StepConfig, get_config
from issuesmith.contract import Andon, StepContext, StepResult
from issuesmith.engine import pre_llm_violations, run_order, text_without_reply_block
from issuesmith.forge import get_forge
from issuesmith.gates.worktree import count_commits_excluding_wip, undo_wip_commits
from issuesmith.lines.develop import no_change
from issuesmith.lines.develop._shared import (
    WIDEN_LINE,
    parse_path_patterns,
    reply_widen_paths,
    widen_candidates,
    widen_option,
)
from issuesmith.resume_findings import (
    PendingFindings,
    clear_pending,
    head_of,
    pending_findings,
)
from issuesmith.verbs.worktree import base_moved_from


def _commits_since_base(worktree: Path, base_branch: str) -> int:
    return count_commits_excluding_wip(worktree, f"origin/{base_branch}..HEAD")


def _context_from_step(ctx: StepContext) -> dict[str, str]:
    return {key: str(value) for key, value in asdict(ctx).items()}


def _stale_design_note(ctx: StepContext) -> str:
    old_base = base_moved_from(Path(ctx.worktree_path), ctx.branch)
    if not old_base:
        return ""
    return (
        "## Design written against an older base\n"
        "\n"
        f"Before implementation started, this branch was moved from base {old_base[:7]} to the\n"
        f"current origin/{ctx.base_branch}. Line numbers and quoted snippets in the issue body\n"
        "may not match the current files. Re-read each file before you edit it and\n"
        "follow the current code where they differ.\n"
    )


def _findings_section(pending: PendingFindings) -> str:
    lines = [
        "## Review findings to fix",
        "",
        "A review rejected the current branch with the findings below. The branch already",
        "holds earlier commits; change the code so each finding is resolved, then commit.",
        "",
    ]
    for row in pending.findings:
        location = f" ({row['location']})" if row["location"] else ""
        lines.append(f"- `{row['rule_id']}`: {row['message']}{location}")
    return "\n".join(lines) + "\n"


def _restored_wip_section(count: int) -> str:
    return (
        "## Unfinished work restored\n"
        "\n"
        "An earlier implementation run of this issue was interrupted. Its work was preserved\n"
        f"as {count} wip commit(s) and has now been moved back into the working tree as\n"
        "uncommitted changes. Check these changes, finish the implementation and commit\n"
        "normally. Do not assume the work is done because the files already exist.\n"
    )


def _render_order(
    ctx: StepContext,
    step: StepConfig,
    body: str,
    pending: PendingFindings | None = None,
    *,
    restored_wip: int = 0,
) -> tuple[str | None, str | None, str | None]:
    """Render the implement template. Returns (order, issue_body_path, error_summary)."""
    if not step.template:
        return None, None, "implement step has no template configured"
    template_path = get_config().paths.template_dir / step.template
    template = Template(template_path.read_text(encoding="utf-8"))
    variables = {key: str(value) for key, value in asdict(ctx).items()}
    variables["issue_body"] = body
    variables["stale_design_note"] = _stale_design_note(ctx)
    needed = set(template.get_identifiers())
    missing = sorted(needed - set(variables) - {"issue_body_file"})
    if missing:
        return None, None, (
            "implementation template uses undefined variables: "
            + ", ".join(missing)
        )
    issue_body_path: str | None = None
    try:
        if "issue_body_file" in needed:
            fd, issue_body_path = tempfile.mkstemp(
                prefix="issuesmith-issue-", suffix=".md"
            )
            os.close(fd)
            Path(issue_body_path).write_text(body, encoding="utf-8")
            variables["issue_body_file"] = issue_body_path
        order = template.substitute(variables)
    except Exception as exc:
        return None, issue_body_path, str(exc)
    if pending is not None:
        order = order.rstrip("\n") + "\n\n" + _findings_section(pending)
    if restored_wip > 0:
        order = order.rstrip("\n") + "\n\n" + _restored_wip_section(restored_wip)
    return order, issue_body_path, None


def _no_commit_widen_andon(ctx: StepContext, stdout: str, candidates: list[str]) -> Andon:
    reason = ""
    for line in reversed(text_without_reply_block(stdout).splitlines()):
        text = line.strip()
        if text and not WIDEN_LINE.match(line):
            reason = text[:500]
            break
    summary = "implementation produced no commit; files outside allow_paths requested"
    if reason:
        summary += f": {reason}"
    options: list[str] = []
    widen = widen_option(candidates)
    if widen is not None:
        options.append(widen)
    options.extend([*redesign_options("implement"), "split", "reject"])
    return Andon(
        kind="decision",
        rule_id="implement.no_commit",
        summary=summary,
        options=options,
        facts={
            "repair_widen_candidates": candidates,
            "widen_allowed_paths": parse_path_patterns(ctx.allow_paths)
            + parse_path_patterns(ctx.derived_allow_paths),
        },
    )


def _no_commit_blocked(summary: str, reason: str = "") -> StepResult:
    return StepResult(
        status="andon",
        andon=Andon(
            kind="blocked",
            rule_id="implement.no_commit",
            summary=summary,
            facts={"no_change_reason": reason} if reason else {},
        ),
    )


def _no_change_comment(check: no_change.NoChangeCheck) -> str:
    listing = "\n".join(f"- `{c.test_id}` ({c.file})" for c in check.tests)
    return (
        "No change was needed: every test this issue repairs already passes on the base "
        f"commit {check.base_commit}.\n\n{listing}"
    )


def _no_commit_result(
    issue: int,
    body: str,
    worktree: Path,
    ctx: StepContext,
    pending: PendingFindings | None,
) -> StepResult:
    plain = "implementation produced no commit"
    try:
        metadata = parse_issue_metadata(body)
    except ValueError:
        return _no_commit_blocked(plain)
    try:
        cases = parse_repairs_tests(metadata)
    except InvalidValueError as exc:
        return _no_commit_blocked(f"{plain}: {exc}")
    if not cases:
        return _no_commit_blocked(plain)
    if pending is not None:
        reason = "review findings are pending"
    else:
        check = no_change.check_repaired_tests(worktree, ctx.base_branch, cases)
        if check.accepted:
            no_change.write_record(issue, check)
            try:
                get_forge().issue_comment(issue, _no_change_comment(check))
            except Exception as exc:
                no_change.clear_record(issue)
                reason = f"comment could not be posted: {exc}"
            else:
                return StepResult(status="done", markers=["IMPL_DONE"])
        else:
            reason = check.reason
    return _no_commit_blocked(f"{plain}; no-change check refused: {reason}", reason)


def run(ctx: StepContext, step: StepConfig) -> StepResult:
    """Invoke the implementation engine with the engine guards."""
    context = _context_from_step(ctx)
    violations = pre_llm_violations(step, context)
    if violations:
        summary = get_config().language.message(
            "engine.pre_llm_gate_violation",
            step="implement",
            messages="; ".join(v.message for v in violations),
        )
        return StepResult(
            status="andon",
            andon=Andon(
                kind="decision",
                rule_id="implement.pre_llm_gate",
                summary=summary,
                options=[*redesign_options("implement"), "split", "reject"],
            ),
        )

    issue = int(ctx.issue_number)
    body = str(get_forge().issue_get(issue, fields=["body"]).get("body") or "")
    worktree = Path(ctx.worktree_path)
    no_change.clear_record(issue)
    pending = pending_findings(issue, "implement")
    restored = undo_wip_commits(worktree, f"origin/{ctx.base_branch}")
    if restored > 0:
        print(
            f"[issuesmith-implement] restored {restored} wip commit(s) into the working tree",
            file=sys.stderr,
        )
    order, issue_body_path, render_err = _render_order(
        ctx, step, body, pending, restored_wip=restored
    )
    if render_err is not None:
        if issue_body_path is not None:
            Path(issue_body_path).unlink(missing_ok=True)
        return StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="implement.render_failed", summary=render_err),
        )
    assert order is not None
    template_name = step.template or "implement.md"
    try:
        run_result = run_order(
            "implementation",
            order,
            cwd=str(worktree),
            template=template_name,
        )
    finally:
        if issue_body_path is not None:
            path = Path(issue_body_path)
            if path.is_file():
                path.unlink()

    if run_result.reported:
        reported = ", ".join(run_result.reported)
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="implement.order_reported",
                summary=f"implementation order reported {reported}",
            ),
        )

    if run_result.returncode != 0 and not run_result.exit_overridden(
        worktree, ctx.base_branch
    ):
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="implement.engine_exit_nonzero",
                summary=f"implementation engine exited {run_result.returncode}",
            ),
        )
    commits = _commits_since_base(worktree, ctx.base_branch)
    if run_result.returncode == 0 and commits < 1:
        candidates = widen_candidates(ctx, reply_widen_paths(run_result.stdout))
        if candidates:
            return StepResult(status="andon", andon=_no_commit_widen_andon(ctx, run_result.stdout, candidates))
        return _no_commit_result(issue, body, worktree, ctx, pending)
    if pending is not None:
        if head_of(str(worktree)) in pending.heads:
            listing = "; ".join(f"{r['rule_id']}: {r['message']}" for r in pending.findings)
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="blocked",
                    rule_id="implement.findings_unaddressed",
                    summary=f"implementation left the rejected head unchanged; findings: {listing}",
                ),
            )
        clear_pending(issue, "implement")
    return StepResult(status="done", markers=["IMPL_DONE"])
