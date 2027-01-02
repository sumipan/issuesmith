"""Review step: branch freshness check, then review dispatch via requires."""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from issuesmith.cli_errors import fail
from issuesmith.config import StepConfig, get_config
from issuesmith.contract import Andon, StepContext, StepResult
from issuesmith.engine import write_reply_block
from issuesmith.forge import get_forge
from issuesmith.lines.develop import no_change
from issuesmith.verbs import map_step_result


def _parse_context(args: list[str]) -> dict[str, str]:
    context: dict[str, str] = {}
    for arg in args:
        if "=" not in arg:
            raise ValueError(f"not in key=value form: {arg!r}")
        key, value = arg.split("=", 1)
        context[key] = value
    return context


_CONTEXT_FILE_KEYS = ("issue_body", "diff")
_AUTO_FIX_COMMIT_MESSAGE = "Apply gate auto-fixes"
_BRANCH_CHECK_TIMEOUT_SEC = 30
_OBJECT_ID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_LANG_EN = Path(__file__).resolve().parents[2] / "lang" / "en.yaml"


def _is_object_id(value: str) -> bool:
    return bool(_OBJECT_ID_RE.fullmatch(value))


def _branch_name_valid(branch: str) -> bool:
    proc = subprocess.run(
        ["git", "check-ref-format", "--branch", branch],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


@functools.lru_cache
def _package_en_messages() -> dict[str, str]:
    raw = yaml.safe_load(_LANG_EN.read_text(encoding="utf-8")) or {}
    messages = raw.get("messages", raw)
    if not isinstance(messages, dict):
        return {}
    return {str(k): str(v) for k, v in messages.items()}


def _language_message(key: str, /, **kwargs: object) -> str:
    pack = get_config().language
    if key in pack.messages:
        return pack.message(key, **kwargs)
    template = _package_en_messages().get(key)
    if template is None:
        raise KeyError(key)
    return template.format(**kwargs)


def _worktree_path(ctx: StepContext) -> Path | None:
    raw = ctx.worktree_path.strip()
    if not raw:
        return None
    path = Path(raw)
    if path.is_absolute():
        return path
    return get_config().root / path


def _git_in_worktree(
    worktree: Path, args: list[str], *, timeout: int = _BRANCH_CHECK_TIMEOUT_SEC
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _tail_stderr(stderr: str) -> str:
    text = (stderr or "").strip()
    return text[-200:] if len(text) > 200 else text


def _branch_check_failed(detail: str) -> StepResult:
    summary = _language_message(
        "review.branch_check_failed",
        detail=detail or "branch check failed",
    )
    return StepResult(
        status="andon",
        andon=Andon(
            kind="broken",
            rule_id="review.branch_check_failed",
            summary=summary,
        ),
    )


def _branch_moved_andon(branch: str) -> StepResult:
    summary = _language_message("review.branch_moved", branch=branch)
    return StepResult(
        status="andon",
        andon=Andon(
            kind="blocked",
            rule_id="review.branch_moved",
            summary=summary,
        ),
    )


def _check_remote_branch_matches_head(worktree: Path, branch: str) -> StepResult | None:
    """Return a StepResult when the review must stop; None when check passes or is skipped."""
    if not _branch_name_valid(branch):
        return _branch_check_failed(f"invalid branch name: {branch}")
    try:
        head_proc = _git_in_worktree(worktree, ["rev-parse", "HEAD"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _branch_check_failed(str(exc))
    if head_proc.returncode != 0:
        return _branch_check_failed(_tail_stderr(head_proc.stderr))
    local_sha = head_proc.stdout.strip()
    if not local_sha:
        return _branch_check_failed("rev-parse returned empty HEAD")
    if not _is_object_id(local_sha):
        return _branch_check_failed("rev-parse returned invalid object id")

    ref = f"refs/heads/{branch}"
    try:
        remote_proc = _git_in_worktree(
            worktree, ["ls-remote", "--heads", "origin", ref]
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _branch_check_failed(str(exc))
    if remote_proc.returncode != 0:
        return _branch_check_failed(_tail_stderr(remote_proc.stderr))

    stdout = (remote_proc.stdout or "").strip()
    if not stdout:
        return None
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if len(lines) != 1:
        return _branch_check_failed("unexpected ls-remote output")
    parts = lines[0].split("\t")
    if len(parts) != 2 or not parts[0].strip():
        return _branch_check_failed("unexpected ls-remote output")
    remote_sha = parts[0].strip()
    remote_ref = parts[1].strip()
    if remote_ref != ref:
        return _branch_check_failed("unexpected ls-remote output")
    if not _is_object_id(remote_sha):
        return _branch_check_failed("unexpected ls-remote output")
    if remote_sha == local_sha:
        return None
    return _branch_moved_andon(branch)


def _commit_tracked_changes(worktree: str) -> str:
    """Commit tracked gate auto-fixes; return git stderr on failure, else \"\"."""
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if not (status.stdout or "").strip():
        return ""
    add = subprocess.run(
        ["git", "add", "-u"],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if add.returncode != 0:
        return add.stderr.strip() or f"git add failed (exit {add.returncode})"
    commit = subprocess.run(
        ["git", "commit", "-m", _AUTO_FIX_COMMIT_MESSAGE],
        cwd=worktree,
        capture_output=True,
        text=True,
        check=False,
    )
    if commit.returncode != 0:
        return commit.stderr.strip() or f"git commit failed (exit {commit.returncode})"
    return ""


class _GitDiffFailed(Exception):
    """``git diff`` against the base branch could not run or exited non-zero."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _git_diff(worktree: str, base_branch: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "diff", f"origin/{base_branch}...HEAD"],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise _GitDiffFailed(str(exc)) from exc
    if proc.returncode != 0:
        raise _GitDiffFailed(
            _tail_stderr(proc.stderr) or f"git diff exited {proc.returncode}"
        )
    return proc.stdout


def _diff_failed_andon(base_branch: str, detail: str) -> StepResult:
    summary = _language_message(
        "review.diff_failed", base_branch=base_branch, detail=detail
    )
    return StepResult(
        status="andon",
        andon=Andon(kind="broken", rule_id="review.diff_failed", summary=summary),
    )


def _rev_parse(worktree: Path, ref: str) -> str:
    try:
        proc = _git_in_worktree(worktree, ["rev-parse", ref])
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unknown ({exc})"
    if proc.returncode != 0:
        return f"unknown ({_tail_stderr(proc.stderr)})"
    return proc.stdout.strip()


def _empty_diff_andon(
    worktree: Path, context: dict[str, str], no_change_reason: str = ""
) -> StepResult:
    base_branch = context["base_branch"]
    branch = (context.get("branch") or "").strip()
    if not branch:
        try:
            proc = _git_in_worktree(worktree, ["branch", "--show-current"])
            branch = proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            branch = ""
    branch = branch or "(detached)"
    head = _rev_parse(worktree, "HEAD")
    base_head = _rev_parse(worktree, f"origin/{base_branch}")
    summary = _language_message(
        "review.empty_diff",
        branch=branch,
        head=head,
        base_branch=base_branch,
        base_head=base_head,
        issue=context["issue_number"],
    )
    return StepResult(
        status="andon",
        andon=Andon(
            kind="blocked",
            rule_id="review.empty_diff",
            summary=summary,
            facts={
                "branch": branch,
                "head": head,
                "base_head": base_head,
                "no_change_reason": no_change_reason,
            },
        ),
    )


def _enrich_review_context(context: dict[str, str], diff: str) -> dict[str, str]:
    """Add ReviewGate optional variables for ``requires: [review]``."""
    merged = dict(context)
    issue = int(merged["issue_number"])
    body = str(get_forge().issue_get(issue, fields=["body"]).get("body") or "")
    merged["issue_body"] = body
    merged["diff"] = diff
    return merged


def run(ctx: StepContext, step: StepConfig) -> StepResult:
    _ = step
    branch = ctx.branch.strip()
    if not branch:
        return StepResult(status="done", markers=["REVIEW_READY"])
    worktree = _worktree_path(ctx)
    if worktree is None:
        return _branch_check_failed("worktree_path is missing")
    blocked = _check_remote_branch_matches_head(worktree, branch)
    if blocked is not None:
        return blocked
    return StepResult(status="done", markers=["REVIEW_READY"])


_REVIEW_DISPATCH_HINT = (
    "usage: python3 -m issuesmith.lines.develop.review dispatch key=value ..."
)


def main(argv: list[str] | None = None) -> int:
    tokens = list(argv if argv is not None else sys.argv[1:])
    if not tokens:
        return fail(
            "MISSING_ARGUMENT",
            "subcommand required",
            _REVIEW_DISPATCH_HINT,
        )
    sub = tokens[0]
    if sub != "dispatch":
        return fail(
            "UNKNOWN_COMMAND",
            f"unknown subcommand: {sub!r}",
            _REVIEW_DISPATCH_HINT,
        )
    if len(tokens) < 2:
        return fail(
            "MISSING_ARGUMENT",
            "dispatch requires key=value arguments",
            _REVIEW_DISPATCH_HINT,
        )
    try:
        raw = _parse_context(tokens[1:])
    except ValueError as exc:
        return fail("INVALID_VALUE", str(exc), _REVIEW_DISPATCH_HINT)
    worktree = raw.get("worktree_path", "")
    if not worktree:
        return fail(
            "MISSING_ARGUMENT",
            "worktree_path is required for review dispatch",
            f"{_REVIEW_DISPATCH_HINT} (include worktree_path=PATH)",
        )
    issue_number = raw.get("issue_number", "")
    if not issue_number:
        return fail(
            "MISSING_ARGUMENT",
            "issue_number is required for review dispatch",
            f"{_REVIEW_DISPATCH_HINT} (include issue_number=NUMBER)",
        )
    try:
        int(issue_number)
    except ValueError:
        return fail(
            "INVALID_VALUE",
            f"issue_number must be an integer: {issue_number!r}",
            f"{_REVIEW_DISPATCH_HINT} (include issue_number=NUMBER)",
        )
    if not raw.get("base_branch", ""):
        return fail(
            "MISSING_ARGUMENT",
            "base_branch is required for review dispatch",
            f"{_REVIEW_DISPATCH_HINT} (include base_branch=BRANCH)",
        )
    err = _commit_tracked_changes(worktree)
    if err:
        return map_step_result(
            StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="review.autofix_commit_failed",
                    summary=f"review: could not commit gate auto-fixes: {err}",
                ),
            ),
            step_id="review",
            context=raw,
        )
    try:
        diff = _git_diff(worktree, raw["base_branch"])
    except _GitDiffFailed as exc:
        return map_step_result(
            _diff_failed_andon(raw["base_branch"], exc.detail),
            step_id="review",
            context=raw,
        )
    if diff == "":
        accepted = no_change.accepted_for_head(
            int(issue_number), Path(worktree), raw["base_branch"]
        )
        if accepted.accepted:
            write_reply_block(outcome="ok", code="REVIEW_PASS")
            return 0
        return map_step_result(
            _empty_diff_andon(Path(worktree), raw, accepted.reason),
            step_id="review",
            context=raw,
        )
    context = _enrich_review_context(raw, diff)
    small = {k: v for k, v in context.items() if k not in _CONTEXT_FILE_KEYS}
    big = {k: v for k, v in context.items() if k in _CONTEXT_FILE_KEYS}
    try:
        fd, name = tempfile.mkstemp(prefix="issuesmith-review-context-", suffix=".json")
        try:
            data = memoryview(json.dumps(big, ensure_ascii=False).encode("utf-8"))
            while data:
                data = data[os.write(fd, data) :]
        finally:
            os.close(fd)
    except OSError as exc:
        return map_step_result(
            StepResult(
                status="andon",
                andon=Andon(
                    kind="broken",
                    rule_id="review.context_file_failed",
                    summary=f"review: could not write the review context file: {exc}",
                ),
            ),
            step_id="review",
            context=raw,
        )
    cmd = [sys.executable, "-m", "issuesmith", "dispatch", "review"]
    for key, value in small.items():
        cmd.append(f"{key}={value}")
    cmd.append(f"context_file={name}")
    os.execv(cmd[0], cmd)
    return 0  # unreachable


if __name__ == "__main__":
    raise SystemExit(main())
