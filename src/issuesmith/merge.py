"""Reusable merge helpers for issuesmith consumers (#4275).

Public API for PR discovery, merge-state lookup, and local merge verification.
Does not reference workflow phase names, labels, comments, templates, Slack,
or ``jobs/`` paths.
"""

from __future__ import annotations

import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ghdag.forge import ForgePort

from issuesmith.forge_api import api_request
from issuesmith.pr_scope import body_refs_issue

_GQL_MERGE_STATE_QUERY = """
query($owner:String!,$name:String!,$number:Int!) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$number) {
      mergeStateStatus
      mergeable
      state
      headRefName
    }
  }
}
"""


@dataclass(frozen=True)
class PrSearchResult:
    number: int | None
    state: str
    stage: str


@dataclass(frozen=True)
class MergeStateInfo:
    merge_state_status: str
    mergeable: str
    state: str
    head_ref_name: str

    @classmethod
    def from_mapping(cls, data: dict[str, str]) -> MergeStateInfo:
        return cls(
            merge_state_status=str(data.get("mergeStateStatus") or "UNKNOWN"),
            mergeable=str(data.get("mergeable") or "UNKNOWN"),
            state=str(data.get("state") or ""),
            head_ref_name=str(data.get("headRefName") or ""),
        )


@dataclass(frozen=True)
class LocalMergeVerifyResult:
    result: str
    verified: bool
    fetch_command: list[str] | None
    merge_tree_command: list[str] | None
    cwd: str | None


def _head_param(repo: str, branch: str) -> str:
    branch = branch.strip()
    if not branch:
        return ""
    if ":" in branch:
        return branch
    owner = repo.split("/", 1)[0] if "/" in repo else ""
    return f"{owner}:{branch}" if owner else branch


def list_pulls(
    client: ForgePort,
    repo: str,
    *,
    state: str = "open",
    head: str | None = None,
) -> list[dict[str, Any]]:
    if not repo:
        return []
    path = f"repos/{repo}/pulls?state={state}&per_page=100"
    if head:
        path += f"&head={urllib.parse.quote(head, safe='')}"
    try:
        data = api_request(client, path)
    except Exception as exc:
        print(f"PR list failed ({exc})", file=sys.stderr)
        return []
    return data if isinstance(data, list) else []


def _title_mentions_issue(title: str, issue_number: int) -> bool:
    return re.search(rf"(?<!\d)#{issue_number}(?!\d)", title) is not None


def find_pr(
    client: ForgePort,
    repo: str,
    branch: str,
    issue_number: int,
) -> PrSearchResult:
    """Progressive PR search: branch -> title -> body Refs #N -> closed."""
    branch = branch.strip()

    if branch:
        head = _head_param(repo, branch)
        pulls = list_pulls(client, repo, state="open", head=head)
        if pulls and isinstance(pulls[0], dict) and isinstance(pulls[0].get("number"), int):
            p = pulls[0]
            return PrSearchResult(
                p["number"], str(p.get("state") or ""), "branch"
            )

    open_pulls = list_pulls(client, repo, state="open")

    for p in open_pulls:
        if not isinstance(p, dict) or not isinstance(p.get("number"), int):
            continue
        title = p.get("title") or ""
        if branch and branch in title:
            return PrSearchResult(p["number"], str(p.get("state") or ""), "title")
        if _title_mentions_issue(title, issue_number):
            return PrSearchResult(p["number"], str(p.get("state") or ""), "title")

    for p in open_pulls:
        if not isinstance(p, dict) or not isinstance(p.get("number"), int):
            continue
        body = p.get("body") or ""
        if body_refs_issue(body, issue_number):
            return PrSearchResult(p["number"], str(p.get("state") or ""), "body_refs")

    all_pulls = list_pulls(client, repo, state="all")
    for p in all_pulls:
        if not isinstance(p, dict) or not isinstance(p.get("number"), int):
            continue
        head_ref = (p.get("head") or {}).get("ref") or ""
        if branch and head_ref == branch:
            return PrSearchResult(p["number"], str(p.get("state") or ""), "closed")
    for p in all_pulls:
        if not isinstance(p, dict) or not isinstance(p.get("number"), int):
            continue
        title = p.get("title") or ""
        body = p.get("body") or ""
        if _title_mentions_issue(title, issue_number) or body_refs_issue(body, issue_number):
            return PrSearchResult(p["number"], str(p.get("state") or ""), "closed")

    return PrSearchResult(None, "", "")


def graphql_merge_state(client: ForgePort, repo: str, number: int) -> MergeStateInfo:
    """Fetch mergeStateStatus via GraphQL; fall back to ForgePort.pr_get."""
    owner, _, name = repo.partition("/")
    graphql_fn = getattr(client, "graphql", None)
    if owner and name and callable(graphql_fn):
        try:
            data = graphql_fn(
                _GQL_MERGE_STATE_QUERY,
                {"owner": owner, "name": name, "number": number},
            )
            pr = (data or {}).get("repository", {}).get("pullRequest")
            if isinstance(pr, dict) and pr.get("mergeStateStatus"):
                return MergeStateInfo.from_mapping(pr)
        except Exception as exc:
            print(
                f"GraphQL mergeStateStatus failed ({exc}); falling back to pr_get",
                file=sys.stderr,
            )

    detail = client.pr_get(number, repo=repo or None)
    return MergeStateInfo.from_mapping(detail)


def get_merge_state(client: ForgePort, repo: str, number: int) -> MergeStateInfo:
    return graphql_merge_state(client, repo, number)


def verify_local_merge(
    worktree: str, base_branch: str, head_ref: str
) -> LocalMergeVerifyResult:
    """Run ``git merge-tree``; return CLEAN / CONFLICT / SKIPPED."""
    if not worktree or not Path(worktree).is_dir() or not head_ref:
        return LocalMergeVerifyResult("SKIPPED", False, None, None, worktree or None)

    fetch_cmd = ["git", "fetch", "origin", base_branch, head_ref]
    fetch = subprocess.run(
        fetch_cmd,
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if fetch.returncode != 0:
        print(f"LOCAL_VERIFY: SKIPPED (fetch failed): {fetch.stderr.strip()}", file=sys.stderr)
        return LocalMergeVerifyResult("SKIPPED", False, fetch_cmd, None, worktree)

    merge_tree_cmd = [
        "git",
        "merge-tree",
        "--write-tree",
        f"origin/{base_branch}",
        f"origin/{head_ref}",
    ]
    tree = subprocess.run(
        merge_tree_cmd,
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if tree.returncode == 0:
        return LocalMergeVerifyResult("CLEAN", True, fetch_cmd, merge_tree_cmd, worktree)
    return LocalMergeVerifyResult("CONFLICT", False, fetch_cmd, merge_tree_cmd, worktree)


__all__ = [
    "LocalMergeVerifyResult",
    "MergeStateInfo",
    "PrSearchResult",
    "find_pr",
    "get_merge_state",
    "graphql_merge_state",
    "list_pulls",
    "verify_local_merge",
]
