"""Publish, open or find a PR, merge, and finalize the reference develop line."""

from __future__ import annotations

import enum
import importlib
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from issuesmith import env as env_vars
from issuesmith.config import StepConfig, get_config
from issuesmith.contract import Andon, StepContext, StepResult
from issuesmith.forge import get_forge
from issuesmith.gitcmd import run_git as _git
from issuesmith.lines.develop._shared import cross_repo as _cross_repo
from issuesmith.lines.develop._shared import target_clone
from issuesmith.merge import verify_local_merge
from issuesmith.verbs.finalize import (
    cleanup_branches,
    cleanup_worktrees,
    close_issue,
    read_result,
    write_result,
)
from issuesmith.verbs.merge import merge_pr, merge_state
from issuesmith.verbs.publish import pr_title_and_body, publish_branch


def _repo_slug(ctx: StepContext) -> str:
    return (ctx.issue_repo.strip() or get_config().repo).strip()


def _target_clone(ctx: StepContext) -> Path:
    return target_clone(
        ctx,
        RuntimeError("target_clone_path is missing for cross-repo merge cleanup"),
    )


_BLOCKED_MERGEABLE = frozenset({"false", "conflicting", "dirty"})
_STATE_WAIT_ATTEMPTS = 5
_STATE_WAIT_SECONDS = 3.0
_CHECK_WAIT_SECONDS = 15.0
_CHECK_WAIT_ATTEMPTS = 28
_CHECK_GRACE_ATTEMPTS = 3
_CHECK_HISTORY_LIMIT = 5
_PASSING_CHECK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")
_BASE_CHANGED_MAX = 3
_REDO_MAX = 2
_REDOABLE_RULE_IDS = frozenset({"merge.rebase_conflict", "merge.push_rejected"})
_PUSH_REJECT_MARKERS = ("non-fast-forward", "fetch first", "rejected")
_AUTO_FIX_COMMIT_MESSAGE = "Apply gate auto-fixes"
_GIT_IDENTITY_ARGS = ("-c", "user.name=issuesmith", "-c", "user.email=issuesmith@localhost")

_sleep = time.sleep


def _commit_gate_autofixes(worktree: Path) -> str:
    """Commit tracked gate auto-fixes; return git stderr on failure, else \"\"."""
    wt = str(worktree)
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=wt,
        capture_output=True,
        text=True,
        check=False,
    )
    if not (status.stdout or "").strip():
        return ""
    add = subprocess.run(
        ["git", "add", "-u"],
        cwd=wt,
        capture_output=True,
        text=True,
        check=False,
    )
    if add.returncode != 0:
        return add.stderr.strip() or f"git add failed (exit {add.returncode})"
    commit = subprocess.run(
        ["git", *_GIT_IDENTITY_ARGS, "commit", "-m", _AUTO_FIX_COMMIT_MESSAGE],
        cwd=wt,
        capture_output=True,
        text=True,
        check=False,
    )
    if commit.returncode != 0:
        return commit.stderr.strip() or f"git commit failed (exit {commit.returncode})"
    return ""


class _RebaseConflict(Exception):
    def __init__(self, files: list[str]) -> None:
        self.files = files
        super().__init__()


class _PushRejected(Exception):
    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__()


def _merge_commit_on_base(repo_dir: Path, sha: str, base: str) -> str | None:
    fetch = _git(repo_dir, "fetch", "origin", base)
    if fetch.returncode != 0:
        detail = (fetch.stderr or fetch.stdout or "").strip()
        return detail or f"git fetch origin {base} failed"
    ancestor = _git(repo_dir, "merge-base", "--is-ancestor", sha, f"origin/{base}")
    if ancestor.returncode == 0:
        return None
    detail = (ancestor.stderr or ancestor.stdout or "").strip()
    if detail:
        return detail
    return f"merge_commit {sha} is not on origin/{base}"


def _push_rejected(stderr: str) -> bool:
    lower = stderr.lower()
    return any(marker in lower for marker in _PUSH_REJECT_MARKERS)


def _rebase_onto_base(worktree: Path, base: str) -> None:
    """Rebase HEAD onto origin/<base> (fetch is the caller's responsibility).

    On conflict: ``rebase --abort`` then ``_RebaseConflict(files)``; other failures are
    ``RuntimeError``.
    """
    rebase = _git(worktree, "rebase", f"origin/{base}")
    if rebase.returncode != 0:
        conflict_proc = _git(worktree, "diff", "--name-only", "--diff-filter=U")
        files = [line.strip() for line in (conflict_proc.stdout or "").splitlines() if line.strip()]
        _git(worktree, "rebase", "--abort")
        if not files:
            detail = (rebase.stderr or rebase.stdout or "").strip()
            raise RuntimeError(detail or "git rebase failed")
        raise _RebaseConflict(files)


def _catch_up_branch(worktree: Path, branch: str, base: str) -> tuple[str, str] | None:
    """Rebase and push when HEAD does not contain origin/<base>; else return None."""
    remote = _git(worktree, "remote", "get-url", "origin")
    if remote.returncode != 0:
        return None

    fetch = _git(worktree, "fetch", "origin", base)
    if fetch.returncode != 0:
        detail = (fetch.stderr or fetch.stdout or "").strip()
        raise RuntimeError(detail or f"git fetch origin {base} failed")

    ancestor = _git(worktree, "merge-base", "--is-ancestor", f"origin/{base}", "HEAD")
    if ancestor.returncode == 0:
        return None

    remote_sha = _remote_branch_sha(worktree, branch)

    old_proc = _git(worktree, "rev-parse", "HEAD")
    if old_proc.returncode != 0:
        detail = (old_proc.stderr or old_proc.stdout or "").strip()
        raise RuntimeError(detail or "git rev-parse HEAD failed")
    old_head = old_proc.stdout.strip()

    _rebase_onto_base(worktree, base)

    new_proc = _git(worktree, "rev-parse", "HEAD")
    if new_proc.returncode != 0:
        detail = (new_proc.stderr or new_proc.stdout or "").strip()
        raise RuntimeError(detail or "git rev-parse HEAD failed")
    new_head = new_proc.stdout.strip()

    if remote_sha:
        push_err = _push_branch_with_lease(worktree, branch, remote_sha)
        if push_err:
            raise _PushRejected(push_err)

    print(
        f"MERGE_REBASE: {branch} {old_head}..{new_head} onto origin/{base}",
        file=sys.stderr,
    )
    return old_head, new_head


def _merge_without_pr(worktree: Path, base: str, *, attempts: int = 3) -> tuple[str, str]:
    """Rebase onto origin/<base> and fast-forward push to origin/<base>."""
    last_stderr = ""
    for _ in range(attempts):
        fetch = _git(worktree, "fetch", "origin", base)
        if fetch.returncode != 0:
            detail = (fetch.stderr or fetch.stdout or "").strip()
            raise RuntimeError(detail or f"git fetch origin {base} failed")

        old_proc = _git(worktree, "rev-parse", f"origin/{base}")
        if old_proc.returncode != 0:
            detail = (old_proc.stderr or old_proc.stdout or "").strip()
            raise RuntimeError(detail or f"git rev-parse origin/{base} failed")
        old_sha = old_proc.stdout.strip()

        _rebase_onto_base(worktree, base)

        push = _git(worktree, "push", "origin", f"HEAD:refs/heads/{base}")
        if push.returncode == 0:
            head_proc = _git(worktree, "rev-parse", "HEAD")
            if head_proc.returncode != 0:
                detail = (head_proc.stderr or head_proc.stdout or "").strip()
                raise RuntimeError(detail or "git rev-parse HEAD failed")
            return old_sha, head_proc.stdout.strip()

        last_stderr = (push.stderr or push.stdout or "").strip()
        if _push_rejected(last_stderr):
            continue
        raise RuntimeError(last_stderr or "git push failed")

    raise _PushRejected(last_stderr)


def _pr_number_from_url(url: str) -> int | None:
    match = re.search(r"/pull/(\d+)(?:\s|$)", url.strip())
    if not match:
        return None
    return int(match.group(1))


def _locate_pr(client, repo: str, branch: str, *, create_url: str = "") -> int | None:
    parsed = _pr_number_from_url(create_url)
    if parsed is not None:
        return parsed
    for pull in client.pr_list(state="open", repo=repo):
        number = pull.get("number")
        if not isinstance(number, int):
            continue
        if str(pull.get("headRefName") or "") == branch:
            return number
    return None


def _is_unknown(state: dict) -> bool:
    mergeable = str(state.get("mergeable") or "").strip().lower()
    return mergeable in ("", "unknown")


def _wait_merge_state(client, repo: str, pr: int) -> dict:
    last: dict = {}
    for attempt in range(_STATE_WAIT_ATTEMPTS):
        last = merge_state(client, repo, pr)
        if not _is_unknown(last):
            return last
        if attempt < _STATE_WAIT_ATTEMPTS - 1 and _STATE_WAIT_SECONDS > 0:
            _sleep(_STATE_WAIT_SECONDS)
    return last


def _mergeable_blocked(state: dict) -> bool:
    mergeable = str(state.get("mergeable") or "").lower()
    return mergeable in _BLOCKED_MERGEABLE


def _classify_checks(checks: list[dict]) -> tuple[list[str], list[str]]:
    pending: list[str] = []
    failed: list[str] = []
    for check in checks:
        name = str(check.get("name") or "unknown")
        status = str(check.get("status") or "").lower()
        if status != "completed":
            pending.append(name)
            continue
        conclusion = check.get("conclusion")
        if conclusion is None:
            failed.append(name)
            continue
        conclusion_l = str(conclusion).lower()
        if conclusion_l not in _PASSING_CHECK_CONCLUSIONS:
            url = str(check.get("html_url") or "").strip()
            failed.append(f"{name} ({url})" if url else name)
    return pending, failed


def _run_id_from_html_url(url: str) -> int | None:
    match = _ACTIONS_RUN_ID_RE.search(url)
    if not match:
        return None
    return int(match.group(1))


def _failed_check_rerun_info(checks: list[dict]) -> tuple[list[str], list[str], list[int | None]]:
    """Display lines, bare names, and Actions run id per failed completed check."""
    display: list[str] = []
    names: list[str] = []
    run_ids: list[int | None] = []
    for check in checks:
        name = str(check.get("name") or "unknown")
        status = str(check.get("status") or "").lower()
        if status != "completed":
            continue
        conclusion = check.get("conclusion")
        if conclusion is None:
            display.append(name)
            names.append(name)
            run_ids.append(None)
            continue
        conclusion_l = str(conclusion).lower()
        if conclusion_l in _PASSING_CHECK_CONCLUSIONS:
            continue
        url = str(check.get("html_url") or "").strip()
        display.append(f"{name} ({url})" if url else name)
        names.append(name)
        run_ids.append(_run_id_from_html_url(url))
    return display, names, run_ids


def _ci_rerun_done(run_ids: list[int | None], runs: dict[int, dict]) -> bool:
    if not run_ids or any(rid is None for rid in run_ids):
        return False
    unique = {rid for rid in run_ids if rid is not None}
    return all(int(runs[rid].get("run_attempt") or 0) >= 2 for rid in unique)


def _pr_checks_failed_andon(
    pr: int,
    parts: str,
    *,
    ci_rerun_done: bool,
    rerun_error: str = "",
) -> StepResult:
    summary = f"PR #{pr} checks failed: {parts}"
    if rerun_error:
        summary = f"{summary}; rerun failed: {rerun_error}"
    return StepResult(
        status="andon",
        andon=Andon(
            kind="blocked",
            rule_id="merge.pr_checks_failed",
            summary=summary,
            facts={"ci_rerun_done": ci_rerun_done},
        ),
    )


class _CheckEvidenceSource(enum.Enum):
    RECENT_PULL_REQUEST = "recent_pull_request"
    WORKFLOW_FILE = "workflow_file"


@dataclass(frozen=True)
class _CheckEvidence:
    source: _CheckEvidenceSource
    detail: str

    def describe(self) -> str:
        if self.source is _CheckEvidenceSource.RECENT_PULL_REQUEST:
            return f"recent pull request {self.detail} had checks"
        return f"{self.detail} runs on pull_request"


def _triggers_on_pull_request(trigger) -> bool:
    names = {"pull_request", "pull_request_target"}
    if isinstance(trigger, str):
        return trigger in names
    if isinstance(trigger, list):
        return any(isinstance(item, str) and item in names for item in trigger)
    if isinstance(trigger, dict):
        return any(isinstance(key, str) and key in names for key in trigger)
    return False


def _workflow_check_evidence(worktree: Path) -> _CheckEvidence | None:
    directory = worktree / ".github" / "workflows"
    if not directory.is_dir():
        return None
    files = sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])
    for path in files:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            continue
        trigger = data.get("on", data.get(True))
        if _triggers_on_pull_request(trigger):
            return _CheckEvidence(_CheckEvidenceSource.WORKFLOW_FILE, path.relative_to(worktree).as_posix())
    return None


def _find_check_evidence(client, repo: str, worktree: Path) -> _CheckEvidence | None:
    pulls = client.pr_list(state="closed", repo=repo or None, limit=_CHECK_HISTORY_LIMIT)
    for row in pulls or []:
        number = row.get("number") if isinstance(row, dict) else None
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        if client.pr_checks(number, repo=repo or None):
            return _CheckEvidence(_CheckEvidenceSource.RECENT_PULL_REQUEST, f"#{number}")
    return _workflow_check_evidence(worktree)


def _no_check_registered_andon(pr: int, waited_seconds: int, evidence: _CheckEvidence | None) -> StepResult:
    expected = f" ({evidence.describe()})" if evidence is not None else ""
    return StepResult(
        status="andon",
        andon=Andon(
            kind="blocked",
            rule_id="merge.pr_checks_timeout",
            summary=(
                f"PR #{pr}: no check was registered after {waited_seconds}s although checks are expected"
                f"{expected}. If the workflows skip this pull request (for example with path filters), "
                "no check will appear; otherwise CI may be slow to start."
            ),
        ),
    )


def _wait_pr_checks(
    client,
    repo: str,
    pr: int,
    polls_left: int,
    *,
    worktree: Path,
) -> tuple[StepResult | None, int, list[str]]:
    grace_empty = 0
    saw_check = False
    evidence: _CheckEvidence | None = None
    evidence_read = False
    max_wait_seconds = int(_CHECK_WAIT_ATTEMPTS * _CHECK_WAIT_SECONDS)
    rerun_passed_names: list[str] = []
    while polls_left > 0:
        polls_left -= 1
        try:
            checks = client.pr_checks(pr, repo=repo or None)
        except Exception as exc:  # noqa: BLE001
            return (
                StepResult(
                    status="andon",
                    andon=Andon(kind="broken", rule_id="merge.pr_checks_error", summary=f"pr_checks failed: {exc}"),
                ),
                polls_left,
                [],
            )
        if not checks:
            grace_empty += 1
            if grace_empty >= _CHECK_GRACE_ATTEMPTS:
                if not evidence_read:
                    try:
                        evidence = _find_check_evidence(client, repo, worktree)
                    except Exception as exc:  # noqa: BLE001
                        return (
                            StepResult(
                                status="andon",
                                andon=Andon(
                                    kind="broken",
                                    rule_id="merge.pr_checks_error",
                                    summary=(
                                        f"PR #{pr}: no check registered and could not read "
                                        f"whether checks are expected: {exc}"
                                    ),
                                ),
                            ),
                            polls_left,
                            [],
                        )
                    evidence_read = True
                if evidence is None:
                    return None, polls_left, rerun_passed_names
            if polls_left > 0:
                _sleep(_CHECK_WAIT_SECONDS)
            continue
        grace_empty = 0
        saw_check = True
        pending, failed = _classify_checks(checks)
        if failed:
            display, names, run_ids = _failed_check_rerun_info(checks)
            parts = ", ".join(display)
            if any(rid is None for rid in run_ids):
                return (
                    _pr_checks_failed_andon(pr, parts, ci_rerun_done=False),
                    polls_left,
                    [],
                )
            unique_run_ids = {rid for rid in run_ids if rid is not None}
            try:
                runs: dict[int, dict] = {}
                for run_id in unique_run_ids:
                    runs[run_id] = client.run_get(run_id, repo=repo or None)
            except Exception as exc:  # noqa: BLE001
                return (
                    _pr_checks_failed_andon(pr, parts, ci_rerun_done=False, rerun_error=str(exc)),
                    polls_left,
                    [],
                )
            if any(str(runs[rid].get("status") or "").lower() != "completed" for rid in unique_run_ids):
                if polls_left <= 0:
                    names_pending = ", ".join(pending or failed)
                    return (
                        StepResult(
                            status="andon",
                            andon=Andon(
                                kind="blocked",
                                rule_id="merge.pr_checks_timeout",
                                summary=(
                                    f"PR #{pr} checks not completed after {max_wait_seconds}s: "
                                    f"{names_pending}"
                                ),
                            ),
                        ),
                        polls_left,
                        [],
                    )
                _sleep(_CHECK_WAIT_SECONDS)
                continue
            if any(int(runs[rid].get("run_attempt") or 0) >= 2 for rid in unique_run_ids):
                return (
                    _pr_checks_failed_andon(
                        pr,
                        parts,
                        ci_rerun_done=_ci_rerun_done(run_ids, runs),
                    ),
                    polls_left,
                    [],
                )
            try:
                for run_id in unique_run_ids:
                    client.run_rerun_failed(run_id, repo=repo or None)
            except Exception as exc:  # noqa: BLE001
                return (
                    _pr_checks_failed_andon(pr, parts, ci_rerun_done=False, rerun_error=str(exc)),
                    polls_left,
                    [],
                )
            rerun_passed_names = names
            polls_left = _CHECK_WAIT_ATTEMPTS
            # Give GitHub time to register the new attempt before re-reading checks.
            _sleep(_CHECK_WAIT_SECONDS)
            continue
        if pending:
            if polls_left <= 0:
                names_pending = ", ".join(pending)
                return (
                    StepResult(
                        status="andon",
                        andon=Andon(
                            kind="blocked",
                            rule_id="merge.pr_checks_timeout",
                            summary=(
                                f"PR #{pr} checks not completed after {max_wait_seconds}s: "
                                f"{names_pending}"
                            ),
                        ),
                    ),
                    polls_left,
                    [],
                )
            _sleep(_CHECK_WAIT_SECONDS)
            continue
        return None, polls_left, rerun_passed_names
    if not saw_check:
        return _no_check_registered_andon(pr, max_wait_seconds, evidence), polls_left, []
    return (
        StepResult(
            status="andon",
            andon=Andon(
                kind="blocked",
                rule_id="merge.pr_checks_timeout",
                summary=f"PR #{pr} checks not completed after {max_wait_seconds}s",
            ),
        ),
        polls_left,
        [],
    )


def _resolve_unknown_merge_state(worktree: Path, base: str, branch: str) -> tuple[dict | None, StepResult | None]:
    verify = verify_local_merge(str(worktree), base, branch)
    if verify.result == "SKIPPED":
        return None, StepResult(
            status="andon",
            andon=Andon(kind="blocked", rule_id="merge.merge_tree_skipped", summary="merge-tree skipped"),
        )
    if verify.result == "CLEAN":
        return {"mergeable": "MERGEABLE"}, None
    if verify.result == "CONFLICT":
        return {"mergeable": "CONFLICTING"}, None
    return None, StepResult(
        status="andon",
        andon=Andon(
            kind="broken",
            rule_id="merge.merge_tree_unexpected",
            summary=f"unexpected merge-tree result: {verify.result!r}",
        ),
    )


def _configured_merge_method() -> str:
    return get_config().merge_method


def _merge_via_pr(
    worktree: Path,
    pr_client,
    pr_repo: str,
    pr: int,
    branch: str,
    base: str,
    *,
    issue_client=None,
    issue: int = 0,
) -> StepResult | None:
    base_changed_tries = 0
    polls_left = _CHECK_WAIT_ATTEMPTS
    while True:
        state = _wait_merge_state(pr_client, pr_repo, pr)
        if _is_unknown(state):
            resolved, early = _resolve_unknown_merge_state(worktree, base, branch)
            if early is not None:
                return early
            assert resolved is not None
            state = resolved

        if _mergeable_blocked(state):
            return _blocked_andon(pr, state)

        wait_result, polls_left, rerun_checks = _wait_pr_checks(
            pr_client, pr_repo, pr, polls_left, worktree=worktree
        )
        if wait_result is not None:
            return wait_result

        if rerun_checks and issue_client is not None and issue:
            try:
                body = get_config().language.message(
                    "merge.ci_rerun_passed",
                    pr=pr,
                    checks=", ".join(rerun_checks),
                )
                issue_client.issue_comment(issue, body)
            except Exception as exc:  # noqa: BLE001
                print(f"merge: could not post ci rerun comment: {exc}", file=sys.stderr)

        try:
            merge_pr(pr_client, pr_repo, pr, method=_configured_merge_method())
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            lower = msg.lower()
            if "required status check" in lower:
                if polls_left <= 0:
                    return StepResult(
                        status="andon",
                        andon=Andon(
                            kind="blocked",
                            rule_id="merge.required_check_pending",
                            summary=(
                                f"PR #{pr} required status check not satisfied: {exc}"
                            ),
                        ),
                    )
                polls_left -= 1
                _sleep(_CHECK_WAIT_SECONDS)
                continue
            if "405" in msg or "Base branch was modified" in msg:
                if base_changed_tries >= _BASE_CHANGED_MAX:
                    return _blocked_andon(
                        pr,
                        state,
                        f"base changed {base_changed_tries} time(s)",
                    )
                base_changed_tries += 1
                continue
            return StepResult(
                status="andon",
                andon=Andon(kind="broken", rule_id="merge.merge_pr_failed", summary=f"merge failed: {exc}"),
            )
        return None


def _blocked_andon(pr: int, state: dict, extra: str = "") -> StepResult:
    summary = f"PR #{pr} is not mergeable: {state}"
    if extra:
        summary = f"{summary}; {extra}"
    return StepResult(
        status="andon",
        andon=Andon(kind="blocked", rule_id="merge.not_mergeable", summary=summary),
    )


def _result_target_repo(ctx: StepContext, issue_repo: str) -> str:
    target = ctx.target_repo.strip()
    return target or issue_repo


def _forge_merge_commit(pr_client, pr_repo: str, pr: int) -> str:
    try:
        data = pr_client.pr_get(pr, repo=pr_repo)
    except Exception:  # noqa: BLE001
        return ""
    merge_commit = data.get("mergeCommit") if isinstance(data, dict) else None
    if not isinstance(merge_commit, dict):
        return ""
    return str(merge_commit.get("oid") or "").strip()


def _result_merge_commit_after_pr(
    worktree: Path,
    base: str,
    pr_client,
    pr_repo: str,
    pr: int,
) -> str:
    fetch = _git(worktree, "fetch", "origin", base)
    if fetch.returncode != 0:
        return "-"
    forge_sha = _forge_merge_commit(pr_client, pr_repo, pr)
    if forge_sha:
        ancestor = _git(worktree, "merge-base", "--is-ancestor", forge_sha, f"origin/{base}")
        if ancestor.returncode == 0:
            return forge_sha
    head_proc = _git(worktree, "rev-parse", "HEAD")
    if head_proc.returncode == 0:
        head_sha = head_proc.stdout.strip()
        rev_proc = _git(
            worktree,
            "rev-list",
            "--first-parent",
            "--ancestry-path",
            f"{head_sha}..origin/{base}",
        )
        if rev_proc.returncode == 0:
            lines = [line.strip() for line in (rev_proc.stdout or "").splitlines() if line.strip()]
            if lines:
                return lines[-1]
    if _configured_merge_method() in ("squash", "rebase"):
        base_proc = _git(worktree, "rev-parse", f"origin/{base}")
        if base_proc.returncode == 0 and base_proc.stdout.strip():
            return base_proc.stdout.strip()
    return "-"


def _result_pr_url(pr_client, pr_repo: str, pr: int) -> str:
    try:
        data = pr_client.pr_get(pr, repo=pr_repo)
        url = str(data.get("url") or data.get("html_url") or "").strip()
        return url or "-"
    except Exception:  # noqa: BLE001
        return "-"


def _emit_merge_result(
    issue_client,
    issue: int,
    *,
    target_repo: str,
    pr: str,
    merge_commit: str,
    version: str,
) -> None:
    try:
        write_result(
            issue_client,
            issue,
            target_repo=target_repo,
            pr=pr,
            merge_commit=merge_commit,
            version=version,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"merge: could not write result comment: {exc}", file=sys.stderr)


def _commits_ahead(worktree: Path, base: str) -> int | None:
    # Some callers exercise merge policy against an in-memory/local-only repository.
    # There is no remote state to compare in that legacy mode, so retain the normal
    # merge path.  Once origin exists, every fetch/count failure is fatal.
    remote = _git(worktree, "remote", "get-url", "origin")
    if remote.returncode != 0:
        return 1
    fetch = _git(worktree, "fetch", "origin", base)
    if fetch.returncode != 0:
        return None
    proc = _git(worktree, "rev-list", "--count", f"origin/{base}..HEAD")
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def _remote_branch_sha(worktree: Path, branch: str) -> str | None:
    fetch = _git(
        worktree,
        "fetch",
        "origin",
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
    )
    if fetch.returncode != 0:
        return None
    proc = _git(worktree, "rev-parse", f"origin/{branch}")
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _prepare_redo(worktree: Path, base: str) -> str | None:
    fetch = _git(worktree, "fetch", "origin", base)
    if fetch.returncode != 0:
        return (fetch.stderr or fetch.stdout or "").strip() or "fetch failed"
    _git(worktree, "rebase", "--abort")
    reset = _git(worktree, "reset", "--hard", f"origin/{base}")
    if reset.returncode != 0:
        return (reset.stderr or reset.stdout or "").strip() or "reset failed"
    return None


def _invoke_redo_step(ctx: StepContext, step: StepConfig) -> StepResult:
    redo_id = step.redo_on_conflict
    if not redo_id:
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="merge.redo_failed",
                summary="redo_on_conflict is not configured",
            ),
        )
    steps = get_config().steps
    redo_step = steps.get(redo_id)
    if redo_step is None or not redo_step.module:
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="merge.redo_failed",
                summary=f"redo step {redo_id!r} is not configured",
            ),
        )
    try:
        mod = importlib.import_module(redo_step.module)
        run_fn = getattr(mod, "run", None)
        if not callable(run_fn):
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.redo_failed",
                    summary=f"redo step {redo_id!r} has no run()",
                ),
            )
        result = run_fn(ctx, redo_step)
    except Exception as exc:  # noqa: BLE001
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="merge.redo_failed",
                summary=str(exc),
            ),
        )
    if not isinstance(result, StepResult):
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="merge.redo_failed",
                summary="redo step returned non-StepResult",
            ),
        )
    return result


def _is_redoable_conflict(result: StepResult) -> bool:
    if result.status != "andon" or result.andon is None:
        return False
    if result.andon.kind != "blocked":
        return False
    rid = result.andon.rule_id
    if rid in _REDOABLE_RULE_IDS:
        return True
    summary = result.andon.summary.lower()
    return "not mergeable" in summary


def _append_redo_exhausted(result: StepResult) -> StepResult:
    andon = result.andon
    assert andon is not None
    extra = "redo attempts=2"
    summary = andon.summary
    if extra not in summary:
        summary = f"{summary}; {extra}"
    return StepResult(
        status="andon",
        andon=Andon(
            kind=andon.kind,
            rule_id=andon.rule_id,
            summary=summary,
            options=list(andon.options),
        ),
    )


def _push_branch_with_lease(worktree: Path, branch: str, remote_sha: str) -> str | None:
    push = _git(
        worktree,
        "push",
        f"--force-with-lease=refs/heads/{branch}:{remote_sha}",
        "origin",
        f"HEAD:refs/heads/{branch}",
    )
    if push.returncode == 0:
        return None
    return (push.stderr or push.stdout or "").strip() or "force-with-lease push failed"


def _cleanup_and_close_issue(
    ctx: StepContext,
    worktree: Path,
    *,
    issue_client,
    issue: int,
    cross: bool,
) -> StepResult | None:
    try:
        if cross:
            clone = _target_clone(ctx)
            cleanup_worktrees(
                get_config().root,
                ctx.issue_number,
                is_cross_repo=True,
                target_clone_path=clone,
            )
        else:
            _cleanup_same_repo(worktree, ctx.issue_number)
        close_issue(issue_client, issue)
    except Exception as exc:  # noqa: BLE001
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="merge.close_issue_failed",
                summary=f"merge: could not clean up or close issue: {exc}",
            ),
        )
    return None


def _complete_no_diff_merge(
    ctx: StepContext,
    worktree: Path,
    *,
    issue_client,
    issue: int,
    issue_repo: str,
    cross: bool,
) -> StepResult:
    try:
        write_result(
            issue_client,
            issue,
            target_repo=_result_target_repo(ctx, issue_repo),
            pr="-",
            merge_commit="-",
            version="-",
        )
    except Exception as exc:  # noqa: BLE001
        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="merge.result_write_failed",
                summary=f"merge: could not write result: {exc}",
            ),
        )
    err = _cleanup_and_close_issue(ctx, worktree, issue_client=issue_client, issue=issue, cross=cross)
    if err is not None:
        return err
    return StepResult(status="done", markers=["MERGE_DONE"], irreversible=True)


def _main_checkout(worktree: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(worktree), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git worktree list failed")
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            return Path(line[len("worktree ") :].strip())
    raise RuntimeError("git worktree list returned no worktrees")


def _cleanup_same_repo(worktree: Path, issue_number: str) -> None:
    config = get_config()
    repo_root = _main_checkout(worktree) if worktree.exists() else config.root
    cleanup_worktrees(repo_root, issue_number, worktrees_dir=config.paths.worktrees_dir)
    cleanup_branches(repo_root, issue_number)


def _merge_without_pr_flow(
    ctx: StepContext,
    worktree: Path,
    *,
    issue_repo: str,
    issue_client,
    issue: int,
    cross: bool,
) -> StepResult:
    base = ctx.base_branch.strip() or "main"
    target_repo = ctx.target_repo.strip()
    try:
        old_sha, new_sha = _merge_without_pr(worktree, base)
    except _RebaseConflict as exc:
        files = ", ".join(exc.files) if exc.files else "(unknown)"
        return StepResult(
            status="andon",
            andon=Andon(
                kind="blocked",
                rule_id="merge.rebase_conflict",
                summary=f"rebase onto origin/{base} conflicts: {files}",
            ),
        )
    except _PushRejected as exc:
        return StepResult(
            status="andon",
            andon=Andon(
                kind="blocked",
                rule_id="merge.push_rejected",
                summary=(f"push to origin/{base} was rejected 3 times: {exc.detail}"),
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="merge.direct_merge_failed", summary=f"merge failed: {exc}"),
        )

    stat_proc = _git(worktree, "diff", "--stat", f"{old_sha}..{new_sha}")
    stat_block = (stat_proc.stdout or "").strip() or "(no changes)"
    comment_body = (
        f"Merged into `{base}` of `{target_repo}` without a pull request: `{new_sha}`\n\n```\n{stat_block}\n```\n"
    )
    try:
        issue_client.issue_comment(issue, comment_body)
    except Exception as exc:  # noqa: BLE001
        return StepResult(
            status="andon",
            andon=Andon(kind="broken", rule_id="merge.comment_failed", summary=f"merge failed: {exc}"),
        )

    if cross:
        clone = _target_clone(ctx)
        cleanup_worktrees(
            get_config().root,
            ctx.issue_number,
            is_cross_repo=True,
            target_clone_path=clone,
        )
    else:
        _cleanup_same_repo(worktree, ctx.issue_number)
    _emit_merge_result(
        issue_client,
        issue,
        target_repo=_result_target_repo(ctx, issue_repo),
        pr="-",
        merge_commit=new_sha,
        version="-",
    )
    close_issue(issue_client, issue)
    return StepResult(status="done", markers=["MERGE_DONE"], irreversible=True)


def _merge_pr_path(
    ctx: StepContext,
    worktree: Path,
    *,
    issue_repo: str,
    issue_client,
    issue: int,
    cross: bool,
    pr_repo: str,
    branch: str,
    use_lease: str | None,
) -> StepResult:
    pr_client = get_forge(repo=pr_repo)
    base = ctx.base_branch.strip() or "main"
    if use_lease:
        push_err = _push_branch_with_lease(worktree, branch, use_lease)
        if push_err:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="blocked",
                    rule_id="merge.redo_lease_failed",
                    summary=push_err,
                ),
            )
    else:
        try:
            _catch_up_branch(worktree, branch, base)
        except _RebaseConflict as exc:
            files = ", ".join(exc.files) if exc.files else "(unknown)"
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="blocked",
                    rule_id="merge.rebase_conflict",
                    summary=f"rebase onto origin/{base} conflicts: {files}",
                ),
            )
        except _PushRejected as exc:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="blocked",
                    rule_id="merge.push_rejected",
                    summary=(
                        f"push of {branch} after rebase onto origin/{base} was rejected: {exc.detail}"
                    ),
                ),
            )
        except RuntimeError as exc:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.base_catch_up_failed",
                    summary=f"base catch-up failed: {exc}",
                ),
            )
        try:
            publish_branch(worktree, branch)
        except Exception as exc:  # noqa: BLE001
            return StepResult(
                status="andon",
                andon=Andon(kind="broken", rule_id="merge.publish_failed", summary=f"publish failed: {exc}"),
            )

    create_url = ""
    pr = _locate_pr(pr_client, pr_repo, branch)
    if pr is None:
        title, body = pr_title_and_body(issue, pr_repo, issue_repo)
        try:
            create_url = str(
                pr_client.pr_create(
                    base=ctx.base_branch,
                    head=branch,
                    title=title,
                    body=body,
                    repo=pr_repo,
                )
            )
        except Exception as exc:  # noqa: BLE001
            return StepResult(
                status="andon",
                andon=Andon(kind="broken", rule_id="merge.pr_create_failed", summary=f"pr_create failed: {exc}"),
            )
        pr = _locate_pr(
            pr_client,
            pr_repo,
            branch,
            create_url=create_url,
        )
        if pr is None:
            return StepResult(
                status="andon",
                andon=Andon(kind="broken", rule_id="merge.pr_not_found", summary="PR not found after create"),
            )

    merge_result = _merge_via_pr(
        worktree,
        pr_client,
        pr_repo,
        pr,
        branch,
        base,
        issue_client=issue_client,
        issue=issue,
    )
    if merge_result is not None:
        return merge_result

    merge_commit = _result_merge_commit_after_pr(worktree, base, pr_client, pr_repo, pr)
    pr_url = _result_pr_url(pr_client, pr_repo, pr)

    if cross:
        clone = _target_clone(ctx)
        cleanup_worktrees(
            get_config().root,
            ctx.issue_number,
            is_cross_repo=True,
            target_clone_path=clone,
        )
    else:
        _cleanup_same_repo(worktree, ctx.issue_number)
    _emit_merge_result(
        issue_client,
        issue,
        target_repo=_result_target_repo(ctx, issue_repo),
        pr=pr_url,
        merge_commit=merge_commit,
        version="-",
    )
    close_issue(issue_client, issue)
    return StepResult(status="done", markers=["MERGE_DONE"], irreversible=True)


def run(ctx: StepContext, step: StepConfig) -> StepResult:
    worktree = Path(ctx.worktree_path)
    if not worktree.is_absolute():
        worktree = get_config().root / worktree
    issue_repo = _repo_slug(ctx)
    cross = _cross_repo(ctx)
    pr_repo = ctx.target_repo.strip() if cross else issue_repo
    issue = int(ctx.issue_number)
    issue_client = get_forge(repo=issue_repo)
    if not worktree.exists():
        try:
            existing_result = read_result(issue_client, issue)
        except Exception as exc:  # noqa: BLE001
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.result_read_failed",
                    summary=f"merge: could not read existing result: {exc}",
                ),
            )
        if existing_result is None:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.worktree_missing",
                    summary=f"merge: worktree does not exist: {worktree}",
                ),
            )
        result_keys = ("pr", "merge_commit", "version")
        all_dash = all(existing_result.get(key, "-") == "-" for key in result_keys)
        if all_dash:
            err = _cleanup_and_close_issue(
                ctx,
                worktree,
                issue_client=issue_client,
                issue=issue,
                cross=cross,
            )
            if err is not None:
                return err
            return StepResult(status="done", markers=["MERGE_DONE"], irreversible=True)

        merge_commit = existing_result.get("merge_commit", "-")
        if merge_commit != "-":
            base = ctx.base_branch.strip() or "main"
            repo_dir = _target_clone(ctx) if cross else get_config().root
            on_base_err = _merge_commit_on_base(repo_dir, merge_commit, base)
            if on_base_err is None:
                err = _cleanup_and_close_issue(
                    ctx,
                    worktree,
                    issue_client=issue_client,
                    issue=issue,
                    cross=cross,
                )
                if err is not None:
                    return err
                return StepResult(status="done", markers=["MERGE_DONE"], irreversible=True)
            summary = f"merge: worktree does not exist: {worktree}; {on_base_err}"
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.worktree_missing",
                    summary=summary,
                ),
            )

        return StepResult(
            status="andon",
            andon=Andon(
                kind="broken",
                rule_id="merge.worktree_missing",
                summary=f"merge: worktree does not exist: {worktree}",
            ),
        )
    target_repo = ctx.target_repo.strip()
    use_no_pr = get_config().merges_without_pr(target_repo)
    branch = ctx.branch.strip()
    base = ctx.base_branch.strip() or "main"

    redo_count = 0
    branch_lease_sha: str | None = None
    from issuesmith.engine import read_redo_env, read_redo_section

    redo_env = read_redo_env()
    if redo_env and redo_env.previous_result is not None:
        prev_section = read_redo_section(redo_env.previous_result)
        if prev_section and prev_section.get("lease"):
            branch_lease_sha = str(prev_section["lease"])

    while True:
        autofix_err = _commit_gate_autofixes(worktree)
        if autofix_err:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.autofix_commit_failed",
                    summary=f"merge: could not commit gate auto-fixes: {autofix_err}",
                ),
            )

        ahead = _commits_ahead(worktree, base)
        if ahead is None:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.count_commits_failed",
                    summary="merge: could not count commits ahead of base",
                ),
            )
        if ahead == 0:
            return _complete_no_diff_merge(
                ctx,
                worktree,
                issue_client=issue_client,
                issue=issue,
                issue_repo=issue_repo,
                cross=cross,
            )

        if use_no_pr:
            result = _merge_without_pr_flow(
                ctx,
                worktree,
                issue_repo=issue_repo,
                issue_client=issue_client,
                issue=issue,
                cross=cross,
            )
        else:
            lease = branch_lease_sha
            result = _merge_pr_path(
                ctx,
                worktree,
                issue_repo=issue_repo,
                issue_client=issue_client,
                issue=issue,
                cross=cross,
                pr_repo=pr_repo,
                branch=branch,
                use_lease=lease,
            )

        if result.status == "done":
            return result
        if step.conflict == "reject" and _is_redoable_conflict(result):
            redo_lease: str | None = None
            if not use_no_pr:
                redo_lease = _remote_branch_sha(worktree, branch)
                if redo_lease is None:
                    return StepResult(
                        status="andon",
                        andon=Andon(
                            kind="broken",
                            rule_id="merge.redo_failed",
                            summary=f"could not fetch origin/{branch} before redo",
                        ),
                    )
            prep_err = _prepare_redo(worktree, base)
            if prep_err:
                return StepResult(
                    status="andon",
                    andon=Andon(
                        kind="broken",
                        rule_id="merge.redo_failed",
                        summary=prep_err,
                    ),
                )
            from issuesmith.engine import write_redo_section, write_reply_block

            merge_step = env_vars.caller_step() or "merge"
            write_redo_section(
                sys.stdout,
                {
                    "step": merge_step,
                    "violations": [],
                    "no_progress": 0,
                    "lease": redo_lease,
                },
            )
            write_reply_block(outcome="rejected", reason="merge conflict")
            return StepResult(status="done", markers=[])
        if not step.redo_on_conflict or not _is_redoable_conflict(result):
            return result
        if redo_count >= _REDO_MAX:
            return _append_redo_exhausted(result)

        if not use_no_pr:
            branch_lease_sha = _remote_branch_sha(worktree, branch)
            if branch_lease_sha is None:
                return StepResult(
                    status="andon",
                    andon=Andon(
                        kind="broken",
                        rule_id="merge.redo_failed",
                        summary=f"could not fetch origin/{branch} before redo",
                    ),
                )

        prep_err = _prepare_redo(worktree, base)
        if prep_err:
            return StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="merge.redo_failed",
                    summary=prep_err,
                ),
            )
        redo_result = _invoke_redo_step(ctx, step)
        if redo_result.status != "done":
            return redo_result
        redo_count += 1
