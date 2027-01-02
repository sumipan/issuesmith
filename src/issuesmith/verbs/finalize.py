"""cleanup_worktrees / cleanup_branches / close_issue / merge result verbs."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from ghdag.forge import ForgePort

from issuesmith.comment_trust import (
    CommentKind,
    CommentTrustUnavailableError,
    TrustedComments,
    trusted_comments,
)


def _git(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)


def _list_worktrees(repo_cwd: Path) -> list[Path]:
    proc = _git(["git", "worktree", "list", "--porcelain"], cwd=repo_cwd)
    if proc.returncode != 0:
        return []
    worktrees: list[Path] = []
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            worktrees.append(Path(line.split(" ", 1)[1]))
    return worktrees


def _remove_worktree(repo_cwd: Path, worktree: Path) -> None:
    removed = _git(["git", "worktree", "remove", "--force", str(worktree)], cwd=repo_cwd)
    if removed.returncode == 0:
        print(f"CLEANUP: removed worktree {worktree}")
    else:
        print(f"CLEANUP: skip worktree {worktree}")


def _cleanup_branches(repo_cwd: Path, issue_number: str, *, external: bool = False) -> None:
    proc = _git(
        [
            "git",
            "branch",
            "--list",
            f"feat/issue-{issue_number}-*",
            f"docs/issue-{issue_number}-*",
            f"issuesmith/issue-{issue_number}-*",
        ],
        cwd=repo_cwd,
    )
    if proc.returncode != 0:
        return
    prefix = "external " if external else ""
    for line in proc.stdout.splitlines():
        branch = line.lstrip("*+ ").strip()
        if not branch:
            continue
        deleted = _git(["git", "branch", "-D", branch], cwd=repo_cwd)
        if deleted.returncode == 0:
            print(f"CLEANUP: removed {prefix}branch {branch}")
        else:
            print(f"CLEANUP: skip {prefix}branch {branch}")


def _close_issue_if_open(client: ForgePort, issue_number: int) -> None:
    state = client.issue_get(issue_number, fields=["state"])["state"]
    if state == "OPEN":
        client.issue_close(issue_number, reason="completed")
        print(f"FINALIZER: closed issue {issue_number}")
    else:
        print(f"FINALIZER: issue {issue_number} already {state} (noop close)")


def cleanup_worktrees(
    repo_cwd: Path,
    issue_number: str,
    *,
    is_cross_repo: bool = False,
    target_clone_path: Path | None = None,
    worktrees_dir: Path | None = None,
) -> None:
    """Remove worktrees and local branches for *issue_number*.

    When *worktrees_dir* is given, worktrees directly below it named
    ``issue-N`` or ``issue-N-*`` are removed; otherwise the default
    ``.claude/worktrees`` layout is matched.

    When *is_cross_repo* is True and *target_clone_path* is provided, the
    external repo's worktrees and branches are cleaned up as well.
    """
    repo_cwd = Path(repo_cwd)
    pattern = re.compile(rf"/\.claude/worktrees/issue-{re.escape(str(issue_number))}(-|/|$)")
    name = f"issue-{issue_number}"
    base = Path(worktrees_dir).resolve() if worktrees_dir is not None else None
    for worktree in _list_worktrees(repo_cwd):
        if base is not None:
            resolved = Path(worktree).resolve()
            selected = resolved.parent == base and (
                resolved.name == name or resolved.name.startswith(name + "-")
            )
        else:
            selected = bool(pattern.search(str(worktree)))
        if selected:
            _remove_worktree(repo_cwd, worktree)
    _cleanup_branches(repo_cwd, str(issue_number))

    if not is_cross_repo or target_clone_path is None:
        return
    target_repo = Path(target_clone_path)
    if not target_repo.is_absolute():
        target_repo = repo_cwd / target_repo
    if not (target_repo / ".git").exists():
        return
    ext_pattern = re.compile(rf"/worktrees/issue-{re.escape(str(issue_number))}(-|/|$)")
    for worktree in _list_worktrees(target_repo):
        if ext_pattern.search(str(worktree)):
            _remove_worktree(target_repo, worktree)
    _cleanup_branches(target_repo, str(issue_number), external=True)


def cleanup_branches(repo_cwd: Path, issue_number: str, *, external: bool = False) -> None:
    """Delete local branches matching the issue pattern in *repo_cwd*."""
    _cleanup_branches(Path(repo_cwd), str(issue_number), external=external)


def close_issue(client: ForgePort, issue_number: int) -> None:
    """Close *issue_number* if it is still open."""
    _close_issue_if_open(client, issue_number)


RESULT_MARKER = "<!-- issuesmith:result -->"


def _comment_has_result_marker(body: str) -> bool:
    return body.lstrip().startswith(RESULT_MARKER)


def _result_kind(body: str) -> CommentKind | None:
    return CommentKind.RESULT if _comment_has_result_marker(body) else None


def _trusted_results(client: ForgePort, issue_number: int) -> TrustedComments:
    return trusted_comments(
        client, issue_number, client.get_issue_comments(issue_number), kind_of=_result_kind
    )


def _unavailable(issue_number: int) -> CommentTrustUnavailableError:
    return CommentTrustUnavailableError(
        f"cannot check who wrote the result comments of Issue #{issue_number}"
    )


def _result_value(value: str) -> str:
    return value if value else "-"


def write_result(
    client: ForgePort,
    issue_number: int,
    *,
    target_repo: str,
    pr: str,
    merge_commit: str,
    version: str,
) -> bool:
    """Write the machine-readable merge result comment, or skip if one exists."""
    trust = _trusted_results(client, issue_number)
    if any(_comment_has_result_marker(str(c.get("body") or "")) for c in trust.comments):
        return False
    if trust.trust_blocked:
        raise _unavailable(issue_number)
    body = "\n".join(
        [
            RESULT_MARKER,
            f"target_repo: {_result_value(target_repo)}",
            f"pr: {_result_value(pr)}",
            f"merge_commit: {_result_value(merge_commit)}",
            f"version: {_result_value(version)}",
        ]
    )
    client.issue_comment(issue_number, body)
    return True


def read_result(client: ForgePort, issue_number: int) -> dict[str, str] | None:
    """Parse the merge result comment for *issue_number*, if present."""
    trust = _trusted_results(client, issue_number)
    for comment in trust.comments:
        body = str(comment.get("body") or "")
        if not _comment_has_result_marker(body):
            continue
        saw_marker = False
        result: dict[str, str] = {}
        for line in body.splitlines():
            if line.lstrip().startswith(RESULT_MARKER):
                saw_marker = True
                continue
            if not saw_marker:
                continue
            if ": " not in line:
                continue
            key, value = line.split(": ", 1)
            result[key] = value
        return result
    if trust.trust_blocked:
        raise _unavailable(issue_number)
    return None


__all__ = [
    "cleanup_worktrees",
    "cleanup_branches",
    "close_issue",
    "read_result",
    "write_result",
]
