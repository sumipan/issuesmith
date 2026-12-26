"""Internal helpers shared by the develop step modules."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Sequence
from pathlib import Path

import issuesmith.engine as engine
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


WIDEN_LINE = re.compile(r"^\s*widen:\s*(\S+)\s*$")


def reply_widen_paths(stdout: str) -> list[str]:
    """Paths from ``widen: <path>`` lines of the reply; prose is never parsed."""
    out: list[str] = []
    for line in engine.text_without_reply_block(stdout).splitlines():
        m = WIDEN_LINE.match(line)
        if m is None:
            continue
        path = m.group(1).strip("`")
        if path:
            out.append(path)
    return out


def parse_path_patterns(raw: str) -> list[str]:
    return [p.lstrip("- ").strip() for p in raw.splitlines() if p.strip()]


def path_allowed(path: str, patterns: list[str]) -> bool:
    if not patterns:
        return False
    return any(fnmatch.fnmatch(path, pat) for pat in patterns)


def widen_candidates(ctx: StepContext, paths: Iterable[str]) -> list[str]:
    """Sorted, de-duplicated paths not covered by the allowed paths of ``ctx``."""
    allow_patterns = parse_path_patterns(ctx.allow_paths)
    derived_patterns = parse_path_patterns(ctx.derived_allow_paths)
    worktree_path = ctx.worktree_path or ctx.target_worktree_path or ""
    out: list[str] = []
    for path in sorted(set(paths)):
        if path_allowed(path, allow_patterns) or path_allowed(path, derived_patterns):
            continue
        if (
            worktree_path
            and not path.endswith("/")
            and not path.startswith("/")
            and ".." not in path.split("/")
            and (Path(worktree_path) / path).is_dir()
        ):
            path = f"{path}/"
        out.append(path)
    return out


def widen_option(candidates: Sequence[str]) -> str | None:
    """``widen:<files>`` option over the safe candidates, or None when none is left."""
    paths = [
        p for p in candidates if not p.startswith("/") and ".." not in p.split("/") and "," not in p
    ]
    if not paths:
        return None
    return f"widen:{','.join(paths)}"
