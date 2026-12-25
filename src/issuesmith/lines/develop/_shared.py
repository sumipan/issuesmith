"""Internal helpers shared by the develop step modules."""

from __future__ import annotations

from pathlib import Path

from issuesmith.config import StepConfig, get_config
from issuesmith.contract import StepContext


def abs_under_config(path: Path) -> Path:
    if path.is_absolute():
        return path
    return get_config().root / path


def cross_repo(ctx: StepContext) -> bool:
    if get_config().host_is_repo_checkout:
        return ctx.is_cross_repo == "true"
    return True


def target_clone(ctx: StepContext, missing_error: Exception) -> Path:
    if ctx.target_clone_path.strip():
        return abs_under_config(Path(ctx.target_clone_path))
    target = ctx.target_repo.strip()
    repo_tail = target.split("/")[-1] if target else ""
    if not repo_tail:
        raise missing_error
    external = get_config().paths.external_dir
    return abs_under_config(Path(external) / repo_tail)


def resolve_step_id(step: StepConfig) -> str | None:
    for step_id, configured in get_config().steps.items():
        if configured is step:
            return step_id
    return None


def worktree_path(ctx: StepContext) -> Path:
    raw = ctx.worktree_path.strip()
    path = Path(raw)
    if path.is_absolute():
        return path
    return get_config().root / path
