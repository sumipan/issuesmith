"""publish_branch verb — public extraction from ops.publish."""

from __future__ import annotations

import subprocess
from pathlib import Path

from issuesmith.ops.publish import (
    PublishResult,
    build_pr_metadata,
    parse_publish_allow_paths,
    publish,
    push_branch,
)


def publish_branch(
    repo_cwd: Path,
    branch: str,
    remote: str = "origin",
    *,
    expected_remote_sha: str | None = None,
) -> None:
    """Push *branch* to *remote*, using force-with-lease when already published.

    Delegates to the rebase-aware push logic in ops.publish for the default
    "origin" remote; falls back to a plain push for non-origin remotes.
    ``expected_remote_sha`` is passed to ``push_branch`` as the lease (origin only).
    """
    repo_cwd = Path(repo_cwd)
    if remote == "origin":
        result = push_branch(repo_cwd, branch, expected_remote_sha=expected_remote_sha)
        if result is not None:
            raise RuntimeError(f"push failed [{result.status}]: {result.stderr}")
        return

    proc = subprocess.run(
        ["git", "-C", str(repo_cwd), "push", "-u", remote, branch],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git push to {remote} failed: {detail}")


def pr_title_and_body(
    issue_number: int,
    repo: str,
    issue_repo: str,
) -> tuple[str, str]:
    """Return PR title and body using the same language-pack keys as ops publish."""
    return build_pr_metadata(issue_number, repo, issue_repo)


def publish_pr(
    worktree: Path,
    *,
    issue_number: int,
    branch: str,
    base_branch: str,
    repo: str,
    issue_repo: str,
    allow_paths: str = "",
) -> PublishResult:
    """Push branch and open or reuse a PR via ops.publish (verb boundary)."""
    worktree = Path(worktree)
    paths = parse_publish_allow_paths(allow_paths if allow_paths.strip() else None)
    try:
        return publish(
            issue_number=issue_number,
            branch=branch,
            base_branch=base_branch,
            worktree=worktree,
            repo=repo,
            issue_repo=issue_repo,
            allow_paths=paths,
        )
    except subprocess.CalledProcessError as exc:
        stderr = ""
        for stream in (exc.stderr, exc.stdout, str(exc)):
            if stream and str(stream).strip():
                stderr = str(stream).strip()
                break
        if not stderr:
            stderr = "git command failed"
        exit_code = exc.returncode if exc.returncode != 0 else 1
        return PublishResult(status="GIT_FAILED", stderr=stderr, exit_code=exit_code)


__all__ = [
    "PublishResult",
    "pr_title_and_body",
    "publish_branch",
    "publish_pr",
]
