"""Prepare a git worktree for the reference develop line."""

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path

from issuesmith import design_snapshot
from issuesmith.config import get_config
from issuesmith.contract import Andon, StepConfig, StepContext, StepResult
from issuesmith.forge import get_forge
from issuesmith.verbs.worktree import (
    WorktreeError,
    ensure_base_included,
    prepare_worktree,
    record_base_moved,
)

_MILESTONE_LABEL = "scope:milestone"


def _repo_root() -> Path:
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise WorktreeError(proc.stderr.strip() or "not a git repository")
    return Path(proc.stdout.strip())


def _abs_under_config(path: Path) -> Path:
    if path.is_absolute():
        return path
    return get_config().root / path


def _cross_repo(ctx: StepContext) -> bool:
    if get_config().host_is_repo_checkout:
        return ctx.is_cross_repo == "true"
    return True


def _target_clone(ctx: StepContext) -> Path:
    if ctx.target_clone_path.strip():
        return _abs_under_config(Path(ctx.target_clone_path))
    target = ctx.target_repo.strip()
    repo_tail = target.split("/")[-1] if target else ""
    if not repo_tail:
        raise WorktreeError("target_clone_path is missing for cross-repo prepare")
    external = get_config().paths.external_dir
    return _abs_under_config(Path(external) / repo_tail)


def _issue_labels(issue_number: str) -> list[str]:
    raw = get_forge().issue_get(int(issue_number), fields=["labels"])["labels"]
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict) and item.get("name"):
            out.append(str(item["name"]))
        elif isinstance(item, str):
            out.append(item)
    return out


def _milestone_parent_block() -> StepResult:
    summary = get_config().language.message("prepare.milestone_parent")
    return StepResult(
        status="andon",
        andon=Andon(
            kind="decision",
            rule_id="prepare.milestone_parent",
            summary=summary,
        ),
    )


def run(ctx: StepContext, step: StepConfig) -> StepResult:
    """Create or verify the worktree at ``ctx.worktree_path``."""
    _ = step
    try:
        labels = _issue_labels(ctx.issue_number)
    except Exception as exc:
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="prepare.labels_fetch_failed",
                summary=f"failed to fetch issue labels: {exc}",
            ),
        )
    if _MILESTONE_LABEL in labels:
        return _milestone_parent_block()
    try:
        cross = _cross_repo(ctx)
        if cross:
            repo_dir = _target_clone(ctx)
            worktree = _abs_under_config(Path(ctx.worktree_path))
        else:
            repo_dir = _repo_root()
            worktree = Path(ctx.worktree_path)
        created = not worktree.exists()
        branch_existed = _branch_exists(repo_dir, ctx.branch)
        if cross:
            prepare_worktree(
                repo_dir,
                ctx.base_branch,
                ctx.branch,
                worktree,
                external_dir=repo_dir,
                target_repo=ctx.target_repo,
            )
        else:
            prepare_worktree(
                repo_dir,
                ctx.base_branch,
                ctx.branch,
                worktree,
            )
    except WorktreeError as exc:
        return StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="prepare.worktree_failed", summary=str(exc)),
        )
    if created:
        failed = _record_design(ctx, repo_dir, worktree, branch_existed=branch_existed)
        if failed is not None:
            return failed
    caught_up = _catch_up_to_base(ctx, worktree)
    if caught_up is not None:
        return caught_up
    return StepResult(status="done", markers=["PREPARE_DONE"])


def _branch_exists(repo_dir: Path, branch: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return proc.returncode == 0


def _cleanup_failure(cmd: list[str]) -> str | None:
    """Run a cleanup command; return a summary fragment when it fails."""
    shown = " ".join(cmd)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return f"; cleanup failed: {shown} : {str(exc)[-300:]}"
    if proc.returncode == 0:
        return None
    err = (proc.stderr or "").strip() or f"exit {proc.returncode}"
    return f"; cleanup failed: {shown} : {err[-300:]}"


def _record_design(
    ctx: StepContext, repo_dir: Path, worktree: Path, *, branch_existed: bool
) -> StepResult | None:
    """Record the design fingerprint for a new worktree; undo the worktree on failure."""
    try:
        body = get_forge().issue_get(int(ctx.issue_number), fields=["body"])["body"]
        design_snapshot.write_snapshot(worktree, body)
    except Exception as exc:
        summary = f"failed to record design snapshot: {exc}"
        cleanup = [["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(worktree)]]
        if not branch_existed:
            cleanup.append(["git", "-C", str(repo_dir), "branch", "-D", ctx.branch])
        for cmd in cleanup:
            summary += _cleanup_failure(cmd) or ""
        return StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="prepare.design_snapshot_failed", summary=summary),
        )
    return None


def _git_out(worktree: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(worktree), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _catch_up_to_base(ctx: StepContext, worktree: Path) -> StepResult | None:
    """Rebase a reused branch onto origin/<base> without discarding its commits.

    Returns an andon result on conflict; records the old base when HEAD moved.
    """
    before = _git_out(worktree, "rev-parse", "HEAD")
    old_base = _git_out(worktree, "merge-base", "HEAD", f"origin/{ctx.base_branch}")
    result = ensure_base_included(
        worktree,
        ctx.base_branch,
        get_forge(),
        int(ctx.issue_number),
        stale_base_comment_template="",
        caller_step="prepare",
        discard_local_only=False,
    )
    if result is not None:
        if result.andon is None:
            return result
        return StepResult.from_andon(
            dataclasses.replace(result.andon, rule_id="prepare.stale_base_conflict")
        )
    after = _git_out(worktree, "rev-parse", "HEAD")
    if before and old_base and after != before:
        record_base_moved(worktree, ctx.branch, old_base)
    return None
