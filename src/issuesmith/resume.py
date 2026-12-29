"""Central resume entry point (#3509).

resume(issue, *, from_step=None, phase=None) unifies recover/redispatch:
  - from_step: ghdag dag recover + in_flight release
  - phase: in_flight release + label reset + queue re-enqueue
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ghdag.forge import get_forge
from ghdag.io import read_jsonl

from issuesmith.cli_errors import fail, raise_failures
from issuesmith.config import get_config
from issuesmith.contract import parse_frontmatter_fields
from issuesmith.design_snapshot import compare_snapshot
from issuesmith.gitcmd import run_git as _git_in_worktree
from issuesmith.projection import phase_steps
from issuesmith.queue import apply_redispatch_labels, handler_for_failed_step, issue_target_meta
from issuesmith.queue_store import EnqueueResult, QueueStore, ResumePayload, in_flight_by_engine
from issuesmith.recovery import frozen_orders_for_issue, order_path_in_command
from issuesmith.worktree import WorktreeError, fetch_base_or_raise

_STALE_BASE_COMMENT_TEMPLATE = """\
## base_branch sync failed (rebase conflict)

`origin/{base_branch}` rebase conflict. Resolve manually and resume.

**Conflict files:**
```
{conflict_files}
```

PIPELINE_STATUS: STALE_BASE"""

_WORKTREE_RE = re.compile(r'worktree_path=([^\s"]+)')
_TARGET_WORKTREE_RE = re.compile(r'target_worktree_path=([^\s"]+)')
_OBJECT_ID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_PREPARE_MODULE = "issuesmith.lines.develop.prepare"


def _default_workflow_name() -> str:
    return get_config().workflow_name()


def _dispatch_records_for_handler(handler: str, issue: int) -> list[dict]:
    path = get_config().paths.exec_jsonl
    if not path.exists():
        return []
    prefix = f"{get_config().workflow_name()}:{handler}:{issue}"
    records: list[dict] = []
    for rec in read_jsonl(path)[0]:
        key = str(rec.get("idempotency_key", ""))
        if key == prefix or key.startswith(f"{prefix}:"):
            records.append(rec)
    return records


def _git_tail(proc: subprocess.CompletedProcess[str], *, max_len: int = 300) -> str:
    err = (proc.stderr or proc.stdout or "").strip()
    if len(err) > max_len:
        err = err[-max_len:]
    return err or f"exit {proc.returncode}"


def _resume_remote_branch_sha(worktree: Path, branch: str) -> tuple[str | None, bool, str]:
    """Return remote SHA, observation status, and failure detail."""
    ref = f"refs/heads/{branch}"
    try:
        proc = _git_in_worktree(worktree, "ls-remote", "--heads", "origin", ref)
    except OSError as exc:
        return None, False, str(exc)
    if proc.returncode != 0:
        return None, False, _git_tail(proc)
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None, True, ""
    if len(lines) != 1:
        return None, False, "unexpected ls-remote output"
    parts = lines[0].split("\t")
    if len(parts) != 2 or parts[1].strip() != ref:
        return None, False, "unexpected ls-remote output"
    sha = parts[0].strip()
    if not _OBJECT_ID_RE.fullmatch(sha):
        return None, False, "unexpected ls-remote object id"
    return sha, True, ""


def _resume_push_after_catch_up(
    worktree: Path,
    *,
    branch: str,
    old_head: str,
    remote_head: str | None,
) -> int:
    try:
        new_head_proc = _git_in_worktree(worktree, "rev-parse", "HEAD")
    except OSError as exc:
        print(f"warning: resume branch snapshot skipped: {exc}", file=sys.stderr)
        return 0
    if new_head_proc.returncode != 0:
        return 0
    new_head = (new_head_proc.stdout or "").strip()
    if (
        not new_head
        or old_head == new_head
        or remote_head is None
        or remote_head != old_head
    ):
        return 0
    ref = f"refs/heads/{branch}"
    try:
        pushed = _git_in_worktree(
            worktree,
            "push",
            f"--force-with-lease={ref}:{old_head}",
            "origin",
            f"HEAD:{ref}",
        )
    except OSError as exc:
        return fail(
            "FAILED",
            f"resume push failed: {exc}",
            "check git credentials, network, and branch protections",
        )
    if pushed.returncode != 0:
        return fail(
            "FAILED",
            f"resume push failed: {_git_tail(pushed)}",
            "resolve git push errors before resuming",
        )
    print(f"RESUME_PUSH: {branch} {old_head}..{new_head}", file=sys.stderr)
    return 0


def _worktree_path_for_resume(issue: int, records: list[dict]) -> Path | None:
    root = get_config().root

    def _path_from_match(raw: str) -> Path:
        path = Path(raw.strip())
        if not path.is_absolute():
            path = root / raw.strip()
        return path

    for rec in records:
        command = str(rec.get("command", ""))
        for pattern in (_WORKTREE_RE, _TARGET_WORKTREE_RE):
            m = pattern.search(command)
            if m:
                return _path_from_match(m.group(1))
        order_path = order_path_in_command(command)
        if order_path is not None:
            if order_path.exists():
                text = order_path.read_text(encoding="utf-8")
                for pattern in (_WORKTREE_RE, _TARGET_WORKTREE_RE):
                    m = pattern.search(text)
                    if m:
                        return _path_from_match(m.group(1))
    for order in frozen_orders_for_issue(issue):
        text = order.read_text(encoding="utf-8")
        for pattern in (_WORKTREE_RE, _TARGET_WORKTREE_RE):
            m = pattern.search(text)
            if m:
                return _path_from_match(m.group(1))
    return None


def _resume_worktree(issue: int) -> Path | None:
    """Worktree recorded for ``issue`` by any phase handler's dispatch records."""
    records: list[dict] = []
    handlers: set[str] = set()
    for ph in get_config().phases:
        handler = getattr(ph, "handler", None)
        if isinstance(handler, str) and handler:
            handlers.add(handler)
    for handler in sorted(handlers):
        records.extend(_dispatch_records_for_handler(handler, issue))
    return _worktree_path_for_resume(issue, records)


def design_state(issue: int, body: str) -> Literal["missing", "match", "mismatch", "invalid"]:
    """Compare the design recorded for the issue's worktree with ``body``."""
    worktree = _resume_worktree(issue)
    if worktree is None:
        return "missing"
    return compare_snapshot(worktree, body)


def _prepare_step() -> str | None:
    steps = [name for name, st in get_config().steps.items() if st.module == _PREPARE_MODULE]
    return steps[0] if len(steps) == 1 else None


def _design_check_applies(from_step: str | None, phase: str | None) -> bool:
    """True when the resume would run the worktree creation step or a later step of its phase."""
    prepare = _prepare_step()
    if prepare is None:
        return False
    owner = next((ph for ph in get_config().phases if prepare in phase_steps(ph)), None)
    if owner is None:
        return False
    if from_step is not None:
        steps = phase_steps(owner)
        return from_step in steps and steps.index(from_step) >= steps.index(prepare)
    return phase is not None and phase == owner.name


_CHANGED_DESIGN_STATES = ("mismatch", "invalid")


def changed_design_state(issue: int, body: str, *, from_step: str) -> str | None:
    """'mismatch' or 'invalid' when resume(issue, from_step=from_step) would be refused
    for a changed design with this body; None otherwise."""
    if not _design_check_applies(from_step, None):
        return None
    state = design_state(issue, body)
    return state if state in _CHANGED_DESIGN_STATES else None


def _refuse_changed_design(issue: int) -> int:
    """Return 1 (after an error line and a hint line) when the design no longer matches the worktree record."""
    cfg = get_config()
    try:
        client = get_forge(repo=cfg.repo)
        body = str(client.issue_get(issue, fields=["body"]).get("body") or "")
    except Exception as exc:
        print(f"warning: resume design check skipped: {exc}", file=sys.stderr)
        return 0
    state = design_state(issue, body)
    if state not in _CHANGED_DESIGN_STATES:
        return 0
    fail(
        "FAILED",
        f"resume: design changed since the worktree was created ({state})",
        f"run python3 -m issuesmith resume {issue} --rebuild to delete the worktree "
        f"{_resume_worktree(issue)} and its branch and resume from step {_prepare_step()}",
    )
    return 1


def _rebuild_git(
    cwd: Path, *args: str, issue: int
) -> subprocess.CompletedProcess[str] | None:
    """Run git in ``cwd``; on failure print an error line and a hint line, and return None."""
    hint = (
        f"fix the git state in {cwd}, then run "
        f"python3 -m issuesmith resume {issue} --rebuild again"
    )
    try:
        proc = _git_in_worktree(cwd, *args)
    except OSError as exc:
        fail("FAILED", f"rebuild: git {args[0]} failed: {' '.join(str(exc).split())}", hint)
        return None
    if proc.returncode != 0:
        fail("FAILED", f"rebuild: git {args[0]} failed: {' '.join(_git_tail(proc).split())}", hint)
        return None
    return proc


def rebuild_from_p0(issue: int) -> int:
    """Delete the issue's worktree and branch (local and remote), then resume from prepare."""
    from issuesmith.worktree import branch_on_remote

    prepare = _prepare_step()
    RBA = f"run python3 -m issuesmith resume {issue} --rebuild again"
    if prepare is None:
        fail(
            "CONFIG_ERROR",
            "rebuild: no single step runs issuesmith.lines.develop.prepare",
            "exactly one step in `steps` must use module issuesmith.lines.develop.prepare; "
            "check with python3 -m issuesmith config show",
        )
        return 1
    worktree = _resume_worktree(issue)
    if worktree is None or not worktree.is_dir():
        fail(
            "NOT_FOUND",
            f"rebuild: no worktree on this host for issue {issue} ({worktree})",
            "run the command on the host that holds the worktree; the path comes from "
            "the worktree_path= record in paths.exec_jsonl",
        )
        return 1

    branch_proc = _rebuild_git(worktree, "branch", "--show-current", issue=issue)
    if branch_proc is None:
        return 1
    branch = (branch_proc.stdout or "").strip()
    if not branch:
        fail(
            "FAILED",
            f"rebuild: worktree {worktree} has a detached HEAD",
            f"check out the issue branch in {worktree}, then {RBA}",
        )
        return 1

    list_proc = _rebuild_git(worktree, "worktree", "list", "--porcelain", issue=issue)
    if list_proc is None:
        return 1
    main_checkout = next(
        (
            Path(line[len("worktree ") :])
            for line in (list_proc.stdout or "").splitlines()
            if line.startswith("worktree ")
        ),
        None,
    )
    if main_checkout is None:
        fail(
            "FAILED",
            "rebuild: git worktree list returned no main checkout",
            f"check git worktree list --porcelain in {worktree}, then {RBA}",
        )
        return 1

    try:
        on_remote = branch_on_remote(worktree, branch)
    except OSError as exc:
        fail(
            "FAILED",
            f"rebuild: cannot read remote branch {branch}: {exc}",
            f"check access to origin from {worktree}, then {RBA}",
        )
        return 1
    if on_remote is None:
        fail(
            "FAILED",
            f"rebuild: cannot read remote branch {branch}; nothing changed",
            f"check access to origin from {worktree}, then {RBA}",
        )
        return 1
    if on_remote and _rebuild_git(
        worktree, "push", "origin", "--delete", f"refs/heads/{branch}", issue=issue
    ) is None:
        return 1

    if _rebuild_git(main_checkout, "worktree", "remove", "--force", str(worktree), issue=issue) is None:
        return 1
    if _rebuild_git(main_checkout, "branch", "-D", branch, issue=issue) is None:
        return 1

    return resume(issue, from_step=prepare, force=True)


if TYPE_CHECKING:
    from ghdag.forge import ForgePort
    from ghdag.status import StepStatus


def resume(
    issue: int,
    *,
    from_step: str | None = None,
    phase: str | None = None,
    workflow: str | None = None,
    handler: str | None = None,
    mark_done: list[str] | None = None,
    force: bool = False,
) -> int:
    """Resume a stalled issue.

    from_step: resume from a specific DAG step (ghdag dag recover equivalent)
    phase: redispatch to phase (label reset + queue re-enqueue)
    workflow: ghdag workflow name passed to ``dag recover --workflow``; defaults to the
        YAML ``name`` (``Config.workflow_name()``) (#3590, #9577)
    handler: ghdag handler name; defaults to the handler owning ``from_step``
    mark_done: steps to mark as success before recovering (requires from_step)
    force: with from_step, re-run the step and everything downstream even if they succeeded
        (done markers and results are cleared; without it recover only re-runs failed /
        pending steps and succeeded ones keep their results)

    Always releases in_flight before acting.
    """
    if from_step is None and phase is None:
        raise ValueError("resume() requires from_step= or phase=")

    if _design_check_applies(from_step, phase):
        rc = _refuse_changed_design(issue)
        if rc != 0:
            return rc

    caller_step = from_step or phase or "resume"
    rc = _catch_up_base_before_resume(issue, caller_step=caller_step)
    if rc != 0:
        return rc

    if from_step is not None:
        return _resume_from_step(
            issue, from_step, workflow=workflow, handler=handler, mark_done=mark_done, force=force
        )

    store = QueueStore()
    store.remove_in_flight(issue)
    assert phase is not None
    return _resume_phase(issue, phase)


def _catch_up_base_before_resume(issue: int, *, caller_step: str) -> int:
    """Fetch base and rebase worktree onto it before resuming; fail closed on conflict."""
    from issuesmith.andon import AndonRecord, raise_andon
    from issuesmith.worktree import ensure_base_included

    cfg = get_config()
    try:
        client = get_forge(repo=cfg.repo)
    except Exception as exc:
        print(f"warning: resume base catch-up skipped: {exc}", file=sys.stderr)
        return 0

    try:
        issue_data = client.issue_get(issue, fields=["body", "number"])
    except Exception as exc:
        print(f"warning: resume base catch-up skipped: {exc}", file=sys.stderr)
        return 0

    meta = parse_frontmatter_fields(str(issue_data.get("body") or ""))
    base_branch = str(meta.get("base_branch") or "main").strip() or "main"
    target_repo, _paths = issue_target_meta(issue_data)

    worktree = _resume_worktree(issue)
    if worktree is None:
        return 0
    if not worktree.is_dir():
        print(
            f"warning: resume base catch-up skipped: worktree not on this host ({worktree})",
            file=sys.stderr,
        )
        return 0

    top = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if top.returncode != 0:
        print("warning: resume base catch-up skipped: not a git worktree", file=sys.stderr)
        return 0
    repo_dir = Path(top.stdout.strip())

    try:
        if target_repo:
            fetch_base_or_raise(repo_dir, base_branch, remote=target_repo)
        else:
            fetch_base_or_raise(repo_dir, base_branch)
    except WorktreeError as exc:
        return fail("FAILED", f"resume base fetch failed: {exc}", exc.hint)

    branch = ""
    old_head = ""
    remote_head: str | None = None
    push_after_catch_up = False

    try:
        branch_proc = _git_in_worktree(worktree, "branch", "--show-current")
        head_proc = _git_in_worktree(worktree, "rev-parse", "HEAD")
    except OSError as exc:
        print(f"warning: resume branch snapshot skipped: {exc}", file=sys.stderr)
    else:
        if branch_proc.returncode != 0 or head_proc.returncode != 0:
            detail = _git_tail(branch_proc if branch_proc.returncode != 0 else head_proc)
            print(f"warning: resume branch snapshot skipped: {detail}", file=sys.stderr)
        else:
            branch = (branch_proc.stdout or "").strip()
            old_head = (head_proc.stdout or "").strip()
            if not old_head:
                print(
                    "warning: resume branch snapshot skipped: empty HEAD",
                    file=sys.stderr,
                )
            elif branch:
                remote_head, remote_ok, remote_detail = _resume_remote_branch_sha(worktree, branch)
                if not remote_ok:
                    print(
                        f"warning: resume remote branch check skipped: {remote_detail}",
                        file=sys.stderr,
                    )
                else:
                    push_after_catch_up = True

    step_result = ensure_base_included(
        worktree,
        base_branch,
        client,
        issue,
        stale_base_comment_template=_STALE_BASE_COMMENT_TEMPLATE,
        caller_step=caller_step,
        discard_local_only=False,
    )
    if step_result is None:
        if push_after_catch_up and branch and old_head:
            rc = _resume_push_after_catch_up(
                worktree,
                branch=branch,
                old_head=old_head,
                remote_head=remote_head,
            )
            if rc != 0:
                return rc
        return 0
    if getattr(step_result, "status", "done") != "andon" or step_result.andon is None:
        return fail(
            "FAILED",
            "resume base catch-up failed",
            "inspect ensure_base_included output and worktree git state",
        )

    spec = step_result.andon
    workflow = cfg.workflow_name()
    raise_andon(
        client,
        AndonRecord(
            id=f"{workflow}:{issue}:{caller_step}:0",
            kind=spec.kind,
            issue=issue,
            step=caller_step,
            summary=spec.summary,
            rule_id=spec.rule_id,
            options=list(spec.options),
        ),
    )
    return 1


def _generation_keys_available() -> bool:
    from issuesmith.recovery import generation_keys_available

    return generation_keys_available()


def _run_ghdag_recover(
    issue: int, handler: str, from_step: str | None, workflow: str | None = None
) -> int:
    cmd = [
        sys.executable,
        "-m",
        "ghdag",
        "dag",
        "recover",
        "--issue",
        str(issue),
        "--handler",
        handler,
    ]
    if workflow:
        cmd.extend(["--workflow", workflow])
    if from_step:
        cmd.extend(["--from", from_step])
    proc = subprocess.run(cmd, check=False)
    return int(proc.returncode)


def _read_step_statuses(issue: int, handler: str, workflow: str) -> list[StepStatus]:
    """Return steps for the current DAG run; raises on I/O or parse errors."""
    from ghdag.dag import running_uuids_from_queue_dir
    from ghdag.status import issue_status

    cfg = get_config()
    running = running_uuids_from_queue_dir(cfg.paths.exec_jsonl.parent)
    result = issue_status(
        issue,
        handler=handler,
        workflow=workflow,
        exec_jsonl_path=cfg.paths.exec_jsonl,
        state_dir=cfg.root / ".pipeline-state",
        done_dir=cfg.paths.done_dir,
        running_uuids=running,
    )
    return result.steps


def _load_step_statuses(
    issue: int, handler: str, workflow: str
) -> list[StepStatus] | None:
    """Return steps for the current DAG run, or None on I/O error (fail closed)."""
    try:
        return _read_step_statuses(issue, handler, workflow)
    except (OSError, ValueError) as exc:
        fail(
            "FAILED",
            f"cannot load step statuses: {exc}",
            "check exec.jsonl, queue state, and ghdag status inputs",
        )
        return None


def _resolve_resume_handler(issue: int, from_step: str, *, announce: bool) -> str:
    table = handler_for_failed_step(from_step)
    inferred = _infer_handler_from_exec(issue, from_step)
    if inferred and inferred != table:
        if announce:
            print(f"handler inferred from exec: {inferred} (table said {table})", file=sys.stderr)
    return inferred or table


def resume_blockers(issue: int, from_step: str) -> list[StepStatus] | None:
    """Upstream steps blocking ``from_step``, or None when statuses cannot be resolved."""
    _resume_log = logging.getLogger(__name__)
    if not _generation_keys_available():
        return None
    try:
        handler = _resolve_resume_handler(issue, from_step, announce=False)
        workflow = _default_workflow_name()
        steps = _read_step_statuses(issue, handler, workflow)
        return _upstream_blockers(steps, from_step)
    except Exception as exc:
        _resume_log.debug("resume_blockers failed: %s", exc, exc_info=True)
        return None


def _exec_step_handlers(issue: int) -> list[tuple[str, str]]:
    """(handler, step_name) of every exec.jsonl row keyed ``<workflow>:<handler>:<issue>[:<gen>]``."""
    path = get_config().paths.exec_jsonl
    workflow = get_config().workflow_name()
    if not path.exists():
        return []
    pairs: list[tuple[str, str]] = []
    for rec in read_jsonl(path)[0]:
        parts = str(rec.get("idempotency_key", "")).split(":")
        if len(parts) < 3 or parts[0] != workflow or parts[2] != str(issue):
            continue
        annotations = rec.get("annotations")
        step = annotations.get("step_name") if isinstance(annotations, dict) else None
        if isinstance(step, str) and step:
            pairs.append((parts[1], step))
    return pairs


def _infer_handler_from_exec(issue: int, step: str) -> str | None:
    """Handler whose DAG ran ``step`` for ``issue`` according to exec.jsonl.

    The workflow YAML table maps m1 / m2 to merge, but the host may run them inside the
    impl DAG; the exec record says which DAG actually has the step.
    """
    return next((h for h, s in _exec_step_handlers(issue) if s == step), None)


def _upstream_blockers(
    steps: list[StepStatus], from_step: str
) -> list[StepStatus]:
    """Return ancestors of from_step whose status blocks re-execution.

    Returned in topological order (upstream first). Statuses that do NOT
    block: success, pending, running.
    """
    if not steps:
        return []

    by_name = {s.step_name: s for s in steps}
    by_uuid = {s.uuid: s for s in steps}

    start = by_name.get(from_step)
    if start is None:
        return []

    # BFS to collect all ancestor UUIDs
    ancestor_uuids: set[str] = set()
    frontier = list(start.depends)
    while frontier:
        uid = frontier.pop()
        if uid in ancestor_uuids:
            continue
        ancestor_uuids.add(uid)
        step = by_uuid.get(uid)
        if step:
            frontier.extend(step.depends)

    ancestors = [s for s in steps if s.uuid in ancestor_uuids]
    if not ancestors:
        return []

    # Topological sort (upstream first) via Kahn's algorithm
    adj: dict[str, list[str]] = {s.uuid: [] for s in ancestors}
    in_deg: dict[str, int] = {s.uuid: 0 for s in ancestors}
    for s in ancestors:
        for dep_uuid in s.depends:
            if dep_uuid in ancestor_uuids:
                adj[dep_uuid].append(s.uuid)
                in_deg[s.uuid] += 1

    by_uuid_anc = {s.uuid: s for s in ancestors}
    queue = [by_uuid_anc[u] for u in ancestor_uuids if in_deg[u] == 0]
    topo: list[StepStatus] = []
    while queue:
        step = queue.pop(0)
        topo.append(step)
        for dep_uid in adj.get(step.uuid, []):
            in_deg[dep_uid] -= 1
            if in_deg[dep_uid] == 0:
                queue.append(by_uuid_anc[dep_uid])

    _non_blocking = {"success", "pending", "running"}
    return [s for s in topo if s.status not in _non_blocking]


def format_blockers_message(
    issue: int, from_step: str, blockers: list[StepStatus]
) -> str:
    blocker_list = ", ".join(f"{b.step_name} ({b.status})" for b in blockers)
    lines = [
        f"cannot resume #{issue} from {from_step!r}: "
        f"upstream step(s) not succeeded: {blocker_list}"
    ]

    roots = [b for b in blockers if b.status != "dep_failed"]
    dep_failed_blockers = [b for b in blockers if b.status == "dep_failed"]

    for root in roots:
        lines.append(
            f"  option 1 (re-run the failed step):   "
            f"python3 -m issuesmith resume {issue} --from {root.step_name}"
        )

    if dep_failed_blockers:
        opt2_from = dep_failed_blockers[0].step_name
    else:
        opt2_from = from_step

    mark_done_flags = "".join(f" --mark-done {r.step_name}" for r in roots)
    lines.append(
        f"  option 2 (its output already exists): "
        f"python3 -m issuesmith resume {issue} --from {opt2_from}{mark_done_flags}"
    )

    return "\n".join(lines)


def _blockers_error(
    issue: int, from_step: str, blockers: list[StepStatus]
) -> tuple[str, str]:
    """Split the blockers text into an error message and a hint."""
    first, *rest = format_blockers_message(issue, from_step, blockers).split("\n")
    return first, "; ".join(line.strip() for line in rest)


def _write_step_mark_done(step: StepStatus) -> None:
    from ghdag.dag import DONE_SUCCESS
    from ghdag.io import mark_done

    cfg = get_config()
    mark_done(cfg.paths.done_dir, step.uuid, DONE_SUCCESS)
    print(f"marked done: {step.step_name} ({step.uuid})", file=sys.stderr)

    if step.result_path:
        p = Path(step.result_path)
        if not p.is_absolute():
            p = cfg.root / step.result_path
        if not p.exists() or p.stat().st_size == 0:
            print(
                f"warning: result file for {step.step_name!r} is missing or empty: {p};"
                " downstream steps that read it may treat the step as skipped",
                file=sys.stderr,
            )



def _phase_for_handler(handler: str) -> str | None:
    return get_config().phase_for_handler(handler)


def downstream_steps(steps: "list[StepStatus]", from_step: str) -> "list[StepStatus]":
    """``from_step`` and every step that (transitively) depends on it."""
    by_name = {s.step_name: s for s in steps}
    start = by_name.get(from_step)
    if start is None:
        return []
    selected = {start.uuid}
    changed = True
    while changed:
        changed = False
        for s in steps:
            if s.uuid not in selected and any(d in selected for d in s.depends):
                selected.add(s.uuid)
                changed = True
    return [s for s in steps if s.uuid in selected]


def _clear_stale_results(steps: "list[StepStatus]", from_step: str, *, force: bool = False) -> None:
    """Delete result files of the steps about to re-run.

    ghdag keeps a non-empty result file and discards the rerun's stdout
    (``result_finalize=preserve_nonempty``), so a re-executed step was judged by its
    previous PIPELINE_STATUS. Clear them before ``dag recover``.

    Only steps that recover will actually re-run are touched: succeeded steps keep their
    results (downstream steps read them) unless ``force`` also resets their done markers.
    """
    cfg = get_config()
    for step in downstream_steps(steps, from_step):
        if step.status == "success" and not force:
            continue
        if not step.result_path:
            continue
        path = Path(step.result_path)
        if not path.is_absolute():
            path = cfg.root / step.result_path
        if path.exists():
            try:
                path.unlink()
                print(f"cleared result: {step.step_name} ({path.name})", file=sys.stderr)
            except OSError as exc:
                print(f"warning: could not clear result for {step.step_name}: {exc}", file=sys.stderr)


def _restore_running_state(issue: int, handler: str) -> None:
    """Put the issue back into the state a running DAG expects.

    When a DAG terminates the observe policy releases in_flight and projects
    ``<phase>-ready`` (#3662). ``resume --from`` restarts the same DAG, so the
    ``<phase>-running`` label (the P3 finalizer requires it) and the in_flight entry
    must come back; before this they were restored by hand on every recovery.
    """
    from dataclasses import replace

    from issuesmith.ops.labels import project_issue
    from issuesmith.queue import issue_target_meta, resolve_engine

    phase = _phase_for_handler(handler)
    if phase is None:
        print(f"resume: no phase for handler {handler}; labels not restored", file=sys.stderr)
        return
    cfg = get_config()
    try:
        client = get_forge(repo=cfg.repo)
        issue_data = client.issue_get(issue, fields=["state", "labels", "body", "number"])
        add, _remove = project_issue(
            client, issue, lambda st: replace(st, phases={**st.phases, phase: "running"})
        )
        if add:
            print(f"restored label: {', '.join(add)}", file=sys.stderr)
        target_repo, allow_paths = issue_target_meta(issue_data)
        role = next((ph.role for ph in cfg.phases if ph.name == phase), "implementation")
        QueueStore().add_in_flight(
            issue,
            resolve_engine(phase),
            role=role,
            phase=phase,
            allow_paths=allow_paths,
            target_repo=target_repo or None,
        )
        print(f"restored in_flight: #{issue} ({phase})", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - the DAG is already recovering; report, do not fail
        print(f"warning: could not restore running state for #{issue}: {exc}", file=sys.stderr)


def _reset_done_markers(steps: "list[StepStatus]", from_step: str) -> None:
    """``--force``: forget the success of from_step and everything downstream."""
    done_dir = get_config().paths.done_dir
    for step in downstream_steps(steps, from_step):
        marker = Path(done_dir) / step.uuid
        if marker.exists():
            marker.unlink()
            print(f"reset done marker: {step.step_name} ({step.uuid})", file=sys.stderr)


def _engine_slot_available(store: QueueStore, issue: int, engine: str) -> bool:
    from issuesmith.queue import required_engines

    concurrency = get_config().concurrency
    role_map = required_engines()
    snap = store.snapshot()
    in_flight = [entry for entry in snap.in_flight if entry.get("issue") != issue]
    counts = in_flight_by_engine(in_flight, role_engine_map=role_map)
    return counts.get(engine, 0) < concurrency.limit(engine)


def _enqueue_from_step_resume(
    issue: int,
    phase: str,
    payload: ResumePayload,
    *,
    store: QueueStore | None = None,
) -> EnqueueResult:
    q = store or QueueStore()
    return q.enqueue(
        issue=issue,
        phase=phase,
        source="resume",
        actor_kind="human",
        priority="high",
        requested_by=["resume"],
        resume_payload=payload,
    )


def _queue_from_step_resume(
    issue: int,
    phase: str,
    engine: str,
    payload: ResumePayload,
) -> int:
    result = _enqueue_from_step_resume(issue, phase, payload)
    print(
        json.dumps(
            {
                "status": "queued",
                "request_id": result.request_id,
                "engine": engine,
                "reason": "engine slot full",
            },
            ensure_ascii=False,
        )
    )
    return 0


def _park_request_for_deps(
    issue: int,
    phase: str,
    payload: ResumePayload,
    client: ForgePort,
) -> str:
    from issuesmith.queue import sync_waiting_deps

    store = QueueStore()
    result = _enqueue_from_step_resume(issue, phase, payload, store=store)
    sync_waiting_deps(
        store,
        client,
        only={result.request_id},
    )
    return result.request_id


def _park_from_step_resume_for_deps(
    issue: int,
    phase: str,
    payload: ResumePayload,
    client: ForgePort,
) -> int:
    request_id = _park_request_for_deps(issue, phase, payload, client)
    print(
        json.dumps(
            {
                "status": "parked",
                "request_id": request_id,
                "reason": "dependencies not satisfied",
            },
            ensure_ascii=False,
        )
    )
    return 0


def park_for_deps(issue: int, phase: str, from_step: str) -> str:
    """Park *issue* in ``waiting_deps`` with a resume payload from *from_step*.

    Returns the request id. Nothing is printed.
    """
    handler = _resolve_resume_handler(issue, from_step, announce=False)
    payload = ResumePayload(
        from_step=from_step,
        handler=handler,
        workflow=_default_workflow_name(),
        force=False,
    )
    client = get_forge(repo=get_config().repo)
    return _park_request_for_deps(issue, phase, payload, client)


def _reserve_in_flight_for_resume(
    issue: int,
    *,
    phase: str,
    engine: str,
    role: str,
    allow_paths: tuple[str, ...],
    target_repo: str | None,
) -> None:
    store = QueueStore()
    store.remove_in_flight(issue)
    store.add_in_flight(
        issue,
        engine,
        role=role,
        phase=phase,
        allow_paths=allow_paths,
        target_repo=target_repo,
    )


def _steps_accept_resume(
    issue: int,
    from_step: str,
    handler: str,
    steps: "list[StepStatus]",
) -> bool:
    if steps:
        return True
    exec_pairs = _exec_step_handlers(issue)
    if not exec_pairs:
        fail(
            "NOT_FOUND",
            f"no steps to reset: #{issue} has no exec.jsonl record (cleaned up?)",
            "to start a new run from main, discarding the worktree changes: "
            f'ghdag trigger --issue {issue} --handler {handler} --redispatch --reason "..."',
        )
        return False
    candidates = sorted({h for h, s in exec_pairs if s == from_step} - {handler})
    fail(
        "NOT_FOUND",
        f"no steps to reset: step {from_step} not found in handler {handler}",
        f"try --handler {'/'.join(candidates) or '…'}",
    )
    return False


def _validate_and_recover_from_step(
    issue: int,
    from_step: str,
    handler: str,
    workflow: str,
    steps: "list[StepStatus]",
    *,
    mark_done: list[str] | None,
    force: bool,
) -> int:
    if not _steps_accept_resume(issue, from_step, handler, steps):
        return 1

    if mark_done is not None:
        by_name = {s.step_name: s for s in steps}
        by_uuid = {s.uuid: s for s in steps}

        start = by_name.get(from_step)
        ancestor_uuids: set[str] = set()
        if start:
            frontier = list(start.depends)
            while frontier:
                uid = frontier.pop()
                if uid in ancestor_uuids:
                    continue
                ancestor_uuids.add(uid)
                dep = by_uuid.get(uid)
                if dep:
                    frontier.extend(dep.depends)

        _markable = {"failed", "cancelled", "skipped"}
        for name in mark_done:
            step = by_name.get(name)
            if step is None:
                return fail(
                    "INVALID_VALUE",
                    f"--mark-done {name!r}: step not found",
                    "pass step names that exist in the current DAG run",
                )
            if step.uuid not in ancestor_uuids:
                return fail(
                    "INVALID_VALUE",
                    f"--mark-done {name!r}: not an ancestor of {from_step!r}",
                    "mark only steps upstream of the resume --from step",
                )
            if step.status not in _markable:
                return fail(
                    "INVALID_VALUE",
                    f"--mark-done {name!r}: status is {step.status!r},"
                    f" must be one of {sorted(_markable)}",
                    "only failed, cancelled, or skipped steps may be marked done",
                )

        blockers = _upstream_blockers(steps, from_step)
        mark_done_set = set(mark_done)
        remaining = [b for b in blockers if b.step_name not in mark_done_set]
        if remaining:
            return fail("FAILED", *_blockers_error(issue, from_step, blockers))

        for name in mark_done:
            _write_step_mark_done(by_name[name])

        return _recover_and_restore(issue, handler, from_step, workflow, steps, force=force)

    blockers = _upstream_blockers(steps, from_step)
    if blockers:
        return fail("FAILED", *_blockers_error(issue, from_step, blockers))

    return _recover_and_restore(issue, handler, from_step, workflow, steps, force=force)


def dispatch_queued_from_step_resume(issue: int, payload: ResumePayload) -> int:
    """Recover a queued from_step resume (in_flight slot reserved by the queue tick)."""
    steps = _load_step_statuses(issue, payload.handler, payload.workflow)
    if steps is None:
        return 1
    mark_done = list(payload.mark_done) if payload.mark_done else None
    return _validate_and_recover_from_step(
        issue,
        payload.from_step,
        payload.handler,
        payload.workflow,
        steps,
        mark_done=mark_done,
        force=payload.force,
    )


def _recover_and_restore(
    issue: int,
    handler: str,
    from_step: str,
    workflow: str,
    steps: "list[StepStatus]",
    *,
    force: bool = False,
) -> int:
    if steps:
        if force:
            _reset_done_markers(steps, from_step)
        from issuesmith.resume_findings import arm_for_resume, reset_redo_counts

        arm_for_resume(issue, steps, from_step)
        reset_redo_counts(steps, from_step)
        _clear_stale_results(steps, from_step, force=force)
    rc = _run_ghdag_recover(issue, handler, from_step, workflow)
    if rc == 0 and steps:
        _restore_running_state(issue, handler)
    return rc


def _resume_from_step(
    issue: int,
    from_step: str,
    *,
    workflow: str | None = None,
    handler: str | None = None,
    mark_done: list[str] | None = None,
    force: bool = False,
) -> int:
    if handler is None:
        handler = _resolve_resume_handler(issue, from_step, announce=True)
    workflow = workflow or _default_workflow_name()
    if not _generation_keys_available():
        return fail(
            "FAILED",
            f"ghdag dag recover is not available; cannot resume from step {from_step!r}",
            "install a ghdag version where python3 -m ghdag dag recover --help succeeds, "
            "then run the resume again",
        )

    steps = _load_step_statuses(issue, handler, workflow)
    if steps is None:
        return 1
    if not _steps_accept_resume(issue, from_step, handler, steps):
        return 1

    phase = _phase_for_handler(handler)
    if phase is None:
        return _validate_and_recover_from_step(
            issue,
            from_step,
            handler,
            workflow,
            steps,
            mark_done=mark_done,
            force=force,
        )

    from issuesmith.queue import issue_target_meta, phase_deps_blocked, phase_role_map, resolve_engine

    def phase_deps_blocked_possible(name: str) -> bool:
        try:
            return "deps_terminal" in cfg.phase(name).advance_when
        except KeyError:
            return False

    engine = resolve_engine(phase)
    role = phase_role_map().get(phase, "implementation")
    cfg = get_config()
    target_repo: str | None = None
    allow_paths: tuple[str, ...] = ()
    client = get_forge(repo=cfg.repo)
    issue_data: dict | None = None
    try:
        issue_data = client.issue_get(
            issue, fields=["state", "labels", "body", "number"]
        )
        target_repo, allow_paths = issue_target_meta(issue_data)
    except Exception as exc:
        print(f"warning: resume slot metadata skipped: {exc}", file=sys.stderr)

    payload = ResumePayload(
        from_step=from_step,
        handler=handler,
        workflow=workflow,
        force=force,
        mark_done=tuple(mark_done or ()),
    )
    if issue_data is None:
        if phase_deps_blocked_possible(phase):
            return _park_from_step_resume_for_deps(issue, phase, payload, client)
    elif phase_deps_blocked(phase, issue_data, client, issue):
        return _park_from_step_resume_for_deps(issue, phase, payload, client)

    store = QueueStore()
    with store.dispatch_lock():
        if not _engine_slot_available(store, issue, engine):
            return _queue_from_step_resume(issue, phase, engine, payload)
        _reserve_in_flight_for_resume(
            issue,
            phase=phase,
            engine=engine,
            role=role,
            allow_paths=allow_paths,
            target_repo=target_repo,
        )

    try:
        rc = _validate_and_recover_from_step(
            issue,
            from_step,
            handler,
            workflow,
            steps,
            mark_done=mark_done,
            force=force,
        )
    except BaseException:
        store.remove_in_flight(issue)
        raise
    if rc != 0:
        store.remove_in_flight(issue)
    return rc


def _resume_phase(issue: int, phase: str) -> int:
    client = get_forge(repo=get_config().repo)
    labels_data = client.issue_get(issue, fields=["labels"])
    current_labels = {
        name
        for lab in (labels_data.get("labels") or [])
        if isinstance(lab, dict) and isinstance(name := lab.get("name"), str) and name
    }
    apply_redispatch_labels(client, issue, phase, current_labels)
    store = QueueStore()
    result = store.enqueue(
        issue=issue,
        phase=phase,
        source="resume",
        actor_kind="human",
        priority="high",
        requested_by=["resume"],
    )
    print(json.dumps({"request_id": result.request_id, "created": result.created}, ensure_ascii=False))
    return 0


def resume_payload(
    issue: int,
    *,
    from_step: str | None = None,
    phase: str | None = None,
    workflow: str | None = None,
    handler: str | None = None,
    mark_done: list[str] | None = None,
    force: bool = False,
    rebuild: bool = False,
) -> dict:
    """Resume (or rebuild) *issue* and return what happened.

    Failures raise :class:`IssuesmithError` instead of printing. Nothing is written
    to stdout: whatever the resume path would have printed comes back as
    ``"stdout"`` and, when it is a JSON object, merged in as ``"result"``. A
    non-zero exit that was not reported through ``fail()`` comes back as ``"rc"``.
    """
    buffer = io.StringIO()
    with raise_failures(), contextlib.redirect_stdout(buffer):
        if rebuild:
            rc = rebuild_from_p0(issue)
        else:
            kwargs: dict = dict(
                from_step=from_step, phase=phase, workflow=workflow, handler=handler
            )
            if mark_done is not None:
                kwargs["mark_done"] = mark_done
            if force:
                if from_step is None:
                    fail(
                        "MISSING_ARGUMENT",
                        "resume: --force requires --from",
                        "pass --from <step> together with --force",
                    )
                kwargs["force"] = True
            rc = resume(issue, **kwargs)
    out = buffer.getvalue()
    result = None
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if lines:
        try:
            parsed = json.loads(lines[-1])
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            result = parsed
    return {"issue": issue, "stdout": out, "result": result, "rc": rc}
