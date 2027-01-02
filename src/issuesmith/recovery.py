"""issuesmith recovery — plan recover vs redispatch and execute operator commands (#2865)."""

from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ghdag.forge import ForgePort, get_forge
from ghdag.io import check_idempotency, read_jsonl

from issuesmith.config import get_config
from issuesmith.queue import (
    apply_redispatch_labels,
    handler_for_failed_step,
    infer_redispatch_phase,
    phase_preconditions,
)
from issuesmith.queue_store import QueueStore

_WORKTREE_RE = re.compile(r'worktree_path=([^\s"]+)')
_TARGET_WORKTREE_RE = re.compile(r'target_worktree_path=([^\s"]+)')


@dataclass(frozen=True)
class Plan:
    action: Literal["recover", "redispatch"]
    reason: str
    command: str
    required_labels: frozenset[str]
    blocked_by: str | None


def _cfg():
    return get_config()


def _repo_root() -> Path:
    return _cfg().root


def _exec_path() -> Path:
    return _cfg().paths.exec_jsonl


def generation_keys_available() -> bool:
    try:
        dag_mod = importlib.import_module("ghdag.dag")
    except ImportError:
        dag_mod = None
    if dag_mod is not None and hasattr(dag_mod, "plan_recover"):
        return True
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "ghdag", "dag", "recover", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False


def _github_client() -> ForgePort:
    return get_forge(repo=_cfg().repo)


def _idempotency_key(handler: str, issue: int, generation: int | None = None) -> str:
    base = f"{_cfg().workflow_name()}:{handler}:{issue}"
    if generation is None or generation == 0:
        return base
    return f"{base}:{generation}"


def _idempotency_consumed(handler: str, issue: int) -> bool:
    key = _idempotency_key(handler, issue)
    if not check_idempotency(_exec_path(), key):
        return True
    if generation_keys_available():
        for gen in range(1, 16):
            if not check_idempotency(_exec_path(), _idempotency_key(handler, issue, gen)):
                return True
    return False


def _handler_records(handler: str, issue: int) -> list[dict[str, Any]]:
    path = _exec_path()
    if not path.exists():
        return []
    prefix = f"{_cfg().workflow_name()}:{handler}:{issue}"
    records: list[dict[str, Any]] = []
    for rec in read_jsonl(path)[0]:
        key = str(rec.get("idempotency_key", ""))
        if key == prefix or key.startswith(f"{prefix}:"):
            records.append(rec)
    return records


def _jobs_dir() -> Path:
    return _exec_path().parent


def order_path_in_command(command: str) -> Path | None:
    """First ``.md`` token of ``command`` located directly in the jobs directory."""
    jobs_resolved = _jobs_dir().resolve(strict=False)
    for token in command.split():
        if not token.endswith(".md"):
            continue
        path = Path(token)
        if not path.is_absolute():
            path = _repo_root() / path
        if path.parent.resolve(strict=False) == jobs_resolved:
            return path
    return None


def frozen_orders_for_issue(issue: int) -> list[Path]:
    jobs_dir = _jobs_dir()
    if not jobs_dir.is_dir():
        return []
    pattern = re.compile(rf"issue_number={issue}(?!\d)")
    found: list[Path] = []
    for path in sorted(jobs_dir.glob("*-shell-order-*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if pattern.search(text):
            found.append(path)
    return found


def _worktree_path_for_issue(issue: int, records: list[dict[str, Any]]) -> Path | None:
    for rec in records:
        command = str(rec.get("command", ""))
        for pattern in (_WORKTREE_RE, _TARGET_WORKTREE_RE):
            m = pattern.search(command)
            if m:
                raw = m.group(1).strip()
                path = Path(raw)
                if not path.is_absolute():
                    path = _repo_root() / raw
                return path
        order_path = order_path_in_command(command)
        if order_path is not None:
            if order_path.exists():
                text = order_path.read_text(encoding="utf-8")
                for pattern in (_WORKTREE_RE, _TARGET_WORKTREE_RE):
                    m = pattern.search(text)
                    if m:
                        raw = m.group(1).strip()
                        path = Path(raw)
                        if not path.is_absolute():
                            path = _repo_root() / raw
                        return path
    for order in frozen_orders_for_issue(issue):
        text = order.read_text(encoding="utf-8")
        for pattern in (_WORKTREE_RE, _TARGET_WORKTREE_RE):
            m = pattern.search(text)
            if m:
                raw = m.group(1).strip()
                path = Path(raw)
                if not path.is_absolute():
                    path = _repo_root() / raw
                return path
    return None


def _prerequisites_intact(issue: int, handler: str) -> tuple[bool, str]:
    records = _handler_records(handler, issue)
    frozen = frozen_orders_for_issue(issue)
    if not frozen and not records:
        return False, "frozen order not found"
    worktree = _worktree_path_for_issue(issue, records)
    if worktree is None:
        return False, "worktree path not found"
    if not worktree.is_dir():
        return False, f"worktree missing: {worktree}"
    for rec in records:
        order_path = order_path_in_command(str(rec.get("command", "")))
        if order_path is not None:
            if order_path.is_file():
                return True, "ok"
    if frozen:
        return True, "ok"
    return False, "frozen order not found"


def _recover_command(issue: int, failed_step: str) -> str:
    return f"python3 -m issuesmith resume {issue} --from {failed_step}"


def _resume_phase_command(issue: int, phase: str) -> str:
    return f"python3 -m issuesmith resume {issue} --phase {phase}"


def _closing_redispatch_blocked(
    issue: int, client: ForgePort, phase_name: str
) -> str | None:
    snap = QueueStore().snapshot()
    recorded = snap.issue_phases.get(issue) if issue in snap.issue_phases else None
    issue_data = client.issue_get(issue, fields=["state", "labels"])
    ok, reason = phase_preconditions(
        phase_name, issue_data, client, issue, recorded=recorded
    )
    if not ok and "PR" in reason:
        return reason
    return None


def plan(
    issue: int,
    failed_step: str,
    labels: set[str],
    *,
    client: ForgePort | None = None,
) -> Plan:
    from issuesmith.projection import issue_progress

    snap = QueueStore().snapshot()
    phases = snap.issue_phases.get(issue) if issue in snap.issue_phases else None
    if phases is None and labels:
        phases = dict(issue_progress(labels, None, get_config()).state.phases)
    handler = handler_for_failed_step(failed_step, phases)
    phase = infer_redispatch_phase(failed_step, phases)
    required = get_config().required_labels(phase)
    consumed = _idempotency_consumed(handler, issue)
    intact, intact_reason = _prerequisites_intact(issue, handler)

    def _closing_blocked() -> str | None:
        cfg = get_config()
        closing = cfg.closing_phase()
        if closing is None or phase != closing.name:
            return None
        if "closing_pr_exists" not in closing.advance_when:
            return None
        gh = client or _github_client()
        return _closing_redispatch_blocked(issue, gh, phase)

    if not consumed:
        if intact:
            command = _recover_command(issue, failed_step)
            return Plan(
                action="recover",
                reason="worktree and frozen order intact; idempotency key not consumed",
                command=command,
                required_labels=frozenset(),
                blocked_by=None,
            )
        blocked = _closing_blocked()
        command = _resume_phase_command(issue, phase)
        return Plan(
            action="redispatch",
            reason=f"prerequisites broken: {intact_reason}",
            command=command,
            required_labels=required,
            blocked_by=blocked,
        )

    if generation_keys_available():
        blocked = _closing_blocked()
        command = _resume_phase_command(issue, phase)
        return Plan(
            action="redispatch",
            reason="idempotency key consumed; queue will bump ghdag generation at dispatch",
            command=command,
            required_labels=required,
            blocked_by=blocked,
        )

    return Plan(
        action="redispatch",
        reason="idempotency key consumed",
        command=_resume_phase_command(issue, phase),
        required_labels=required,
        blocked_by="idempotency key consumed; needs a ghdag generation-bumped key (#2876)",
    )


def requeue_phase(
    issue: int,
    *,
    phase: str,
    reason: str = "",
) -> int:
    # Drop stale in_flight first: with it in place a re-enqueue is never dispatched.
    QueueStore().remove_in_flight(issue)

    labels_data = _github_client().issue_get(issue, fields=["labels"])
    label_names = {
        name
        for lab in (labels_data.get("labels") or [])
        if isinstance(lab, dict) and isinstance(name := lab.get("name"), str) and name
    }
    failed_step = {p.name: p.entry_step for p in get_config().phases}[phase]
    plan_obj = plan(issue, failed_step, label_names)

    if plan_obj.blocked_by:
        print(plan_obj.blocked_by, file=sys.stderr)
        return 1

    if plan_obj.action == "recover":
        print(
            f"requeue not needed: {plan_obj.reason}. try: {plan_obj.command}",
            file=sys.stderr,
        )
        return 1

    client = _github_client()
    changed = apply_redispatch_labels(client, issue, phase, label_names)
    if not changed and plan_obj.action != "redispatch":
        print("no label changes required", file=sys.stderr)

    store = QueueStore()
    result = store.enqueue(
        issue=issue,
        phase=phase,
        source="recovery",
        actor_kind="human",
        priority="high",
        requested_by=[reason or "recovery"],
    )
    print(json.dumps({"request_id": result.request_id, "created": result.created}, ensure_ascii=False))
    return 0
