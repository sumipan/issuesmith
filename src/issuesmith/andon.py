"""Andon (paper lantern) — typed stop-the-line signals posted as Issue comment yaml blocks.

kind is one of: decision / blocked / broken
id format: <workflow>:<issue>:<step>:<gen>
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import subprocess
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, Mapping, Protocol, runtime_checkable

import yaml

from issuesmith import env
from issuesmith.comment_trust import (
    CommentKind,
    CommentTrustUnavailableError,
    TrustedComments,
    trusted_comments,
)
from issuesmith.config import ConfigError
from issuesmith.contract import ANDON_KINDS, check_andon_kind
from issuesmith.errors import InvalidValueError, IssuesmithError
from issuesmith.metrics_events import parent_uuid, utc_ts
from issuesmith.projection import IssueState
from issuesmith.queue_store import QueueStore
from issuesmith.resume import (
    changed_design_state,
    design_state,
    format_blockers_message,
    rebuild_from_p0,
    resume,
    resume_blockers,
)

logger = logging.getLogger(__name__)


class ResumeBlockedError(IssuesmithError, ValueError):
    """Resume would fail upstream blocker checks; andon must stay open."""

    code = "FAILED"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint if hint is not None else "answer with one of the options above",
        )


class AndonNotFoundError(IssuesmithError, KeyError):
    """No unanswered andon has the given id."""

    code = "NOT_FOUND"

    def __init__(self, andon_id: str, *, answered_action: str | None = None) -> None:
        message = (
            f"Andon not found: {andon_id}"
            if answered_action is None
            else f"Andon already answered: {andon_id} (answer: {answered_action})"
        )
        super().__init__(
            message,
            hint="run `issuesmith andon list` to see the open andon ids",
        )
        self.andon_id = andon_id
        self.answered_action = answered_action

    def __str__(self) -> str:
        return self.message


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


_CAUSE_STRENGTH: dict[str, int] = {
    "base_failure": 7,
    "issue_design": 6,
    "environment": 5,
    "line_defect": 4,
    "review_failed": 3,
    "contention": 2,
    "transient": 1,
    "unknown": 0,
}

_TRANSIENT_FAILURE_CLASSES = frozenset({"TIMEOUT", "ENGINE_ERROR", "QUOTA_EXHAUSTED"})
_ENVIRONMENT_FAILURE_CLASSES = frozenset(
    {"AUTH", "ENGINE_ENVIRONMENT_ERROR", "INTERACTIVE_PROMPT"}
)

_LINE_DEFECT_ERROR_CODES = ("CONFIG_ERROR", "CONFIG_UNKNOWN_KEY", "CONFIG_UNKNOWN_GATE")
_PAUSED_MARKERS = ("All engines paused for role ", "cause=route_empty")

_BUILTIN_RULE_PREFIX_CAUSES: tuple[tuple[str, str], ...] = (
    ("tests.interrupted", "transient"),
    ("base_freshness.fetch_transient_exhausted", "transient"),
    ("base_freshness.merge_commit", "contention"),
    ("base_freshness.rebase_conflict", "contention"),
    ("base_freshness.rebase_failed", "environment"),
    ("review.branch_moved", "contention"),
    ("review.empty_diff", "contention"),
    ("review.diff_failed", "environment"),
    ("merge.rebase_conflict", "contention"),
    ("merge.push_rejected", "contention"),
    ("p0.base_rebase_conflict", "contention"),
    ("tests.environment", "environment"),
    ("tests.timeout", "environment"),
    ("design_lint", "issue_design"),
    ("ac_format", "issue_design"),
    ("ac_contract", "issue_design"),
    ("scope_breadth", "issue_design"),
    ("scope_coupling", "issue_design"),
    ("pr_scope", "issue_design"),
    ("deps", "issue_design"),
    ("migration_plan", "issue_design"),
    ("milestone_consistency", "issue_design"),
    ("allow_paths_forbidden", "issue_design"),
    ("merge.redo_failed", "line_defect"),
    ("review.", "review_failed"),
    ("repair.gave_up", "issue_design"),
    ("design.declined", "issue_design"),
    ("design.reply_invalid", "transient"),
    ("design.not_needed", "issue_design"),
    ("design.verify_failed", "issue_design"),
    ("design.misconfigured", "line_defect"),
    ("split", "issue_design"),
    ("split.misconfigured", "line_defect"),
    ("step.exit_nonzero", "transient"),
    ("engine.process_failed", "transient"),
    ("merge.redo_lease_failed", "contention"),
    ("prepare.milestone_parent", "issue_design"),
    ("implement.pre_llm_gate", "issue_design"),
    ("implement.render_failed", "line_defect"),
    ("implement.findings_unaddressed", "review_failed"),
    ("implement.engine_exit_nonzero", "transient"),
    ("merge.pr_checks_error", "transient"),
    ("merge.pr_checks_timeout", "transient"),
    ("merge.merge_tree_unexpected", "line_defect"),
    ("merge.required_check_pending", "transient"),
    ("merge.merge_pr_failed", "transient"),
    ("merge.not_mergeable", "contention"),
    ("merge.close_issue_failed", "transient"),
    ("merge.result_write_failed", "environment"),
    ("merge.comment_failed", "transient"),
    ("merge.pr_create_failed", "transient"),
    ("merge.pr_not_found", "transient"),
    ("merge.result_read_failed", "environment"),
    ("merge.worktree_missing", "environment"),
    ("merge.autofix_commit_failed", "environment"),
    ("merge.count_commits_failed", "environment"),
    ("prepare.labels_fetch_failed", "transient"),
    ("prepare.worktree_failed", "environment"),
    ("prepare.design_snapshot_failed", "environment"),
    ("prepare.stale_base_conflict", "contention"),
    ("step.module_import_failed", "line_defect"),
    ("step.module_no_run", "line_defect"),
    ("step.label_write_forbidden", "line_defect"),
    ("step.no_module", "line_defect"),
    ("step.repair_reentered", "line_defect"),
    ("step.not_found", "line_defect"),
)


def _normalize_facts(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return dict(raw)


def _rule_ids_from_andon(andon: AndonRecord) -> list[str]:
    facts = andon.facts or {}
    rule_ids = facts.get("rule_ids")
    if isinstance(rule_ids, list):
        return sorted({str(r) for r in rule_ids if r})
    if andon.rule_id:
        return [andon.rule_id]
    return []


def _longest_prefix_cause(rule_id: str, table: list[tuple[str, str]]) -> str | None:
    best_len = -1
    best_cause: str | None = None
    for prefix, cause in table:
        matches = rule_id.startswith(prefix) if prefix.endswith(".") else (
            rule_id == prefix or rule_id.startswith(prefix + ".")
        )
        if matches:
            if len(prefix) > best_len:
                best_len = len(prefix)
                best_cause = cause
            elif len(prefix) == best_len:
                best_cause = cause
    return best_cause


_AUTO_RERUN_MAX = 1


def _cause_table() -> list[tuple[str, str]]:
    return list(_BUILTIN_RULE_PREFIX_CAUSES)


def _has_model_unavailable(andon: AndonRecord) -> bool:
    from issuesmith.gates import is_review_model_unavailable_rule_id

    return any(
        is_review_model_unavailable_rule_id(r) for r in _rule_ids_from_andon(andon)
    )


def _rule_id_cause(rule_id: str) -> str | None:
    from issuesmith.gates import is_review_model_unavailable_rule_id

    if is_review_model_unavailable_rule_id(rule_id):
        return "line_defect"
    if rule_id.startswith("review.") and rule_id.endswith(".engine_error"):
        return "transient"
    return _longest_prefix_cause(rule_id, _cause_table())


def _stronger_cause(a: str, b: str) -> str:
    return a if _CAUSE_STRENGTH.get(a, 0) >= _CAUSE_STRENGTH.get(b, 0) else b


def _task_failed_cause(facts: Mapping[str, Any]) -> str | None:
    tail = facts.get("stderr_tail")
    if not isinstance(tail, str):
        return None
    if any(f"error[{code}]" in tail for code in _LINE_DEFECT_ERROR_CODES):
        return "line_defect"
    if any(marker in tail for marker in _PAUSED_MARKERS):
        return "transient"
    return None


def classify_cause(andon: AndonRecord) -> str:
    facts = andon.facts or {}
    if facts.get("trigger") == "gate_error":
        return "line_defect"
    if _rule_ids_from_andon(andon) == ["task.failed"]:
        task_cause = _task_failed_cause(facts)
        if task_cause is not None:
            return task_cause
    failure_class = facts.get("failure_class")
    if isinstance(failure_class, str):
        if failure_class in _TRANSIENT_FAILURE_CLASSES:
            return "transient"
        if failure_class in _ENVIRONMENT_FAILURE_CLASSES:
            return "environment"
    rule_ids = _rule_ids_from_andon(andon)
    issue_gate_rule_ids: set[str] = set()
    if facts.get("trigger") == "non_repairable":
        raw_issue_gate = facts.get("issue_gate_rule_ids")
        if isinstance(raw_issue_gate, list):
            issue_gate_rule_ids = {str(r) for r in raw_issue_gate if r}
    if rule_ids:
        agg = "unknown"
        for rid in rule_ids:
            mapped = _rule_id_cause(rid)
            if rid == "repair.gave_up":
                base_ids = facts.get("base_failure_test_ids")
                if isinstance(base_ids, list) and base_ids:
                    mapped = "base_failure"
            if mapped is None and rid in issue_gate_rule_ids:
                mapped = "issue_design"
            if mapped is not None:
                agg = _stronger_cause(agg, mapped)
        if agg != "unknown":
            return agg
    return "unknown"


def _signature_rule_ids(data: AndonRecord | Mapping[str, Any]) -> str:
    facts = (
        data.facts or {}
        if isinstance(data, AndonRecord)
        else _normalize_facts(data.get("facts"))
    )
    rule_ids = facts.get("rule_ids")
    if isinstance(rule_ids, list):
        normalized = sorted({r for r in rule_ids if isinstance(r, str)})
        if normalized:
            return ",".join(normalized)
    rule_id = data.rule_id if isinstance(data, AndonRecord) else data.get("rule_id")
    if isinstance(rule_id, str):
        return rule_id
    return ""


def diagnosis_signature(andon: AndonRecord | Mapping[str, Any]) -> str:
    """Deterministic 12-char hex signature for bundling diagnose candidates."""
    if isinstance(andon, AndonRecord):
        cause = classify_cause(andon)
        facts = andon.facts or {}
    else:
        facts = _normalize_facts(andon.get("facts"))
        rule_id = andon.get("rule_id")
        proxy = AndonRecord(
            id="",
            kind="blocked",
            issue=0,
            step="",
            summary="",
            rule_id=rule_id if isinstance(rule_id, str) else "",
            facts=facts,
        )
        cause = classify_cause(proxy)
    failed = facts.get("failed_step")
    failed_s = failed if isinstance(failed, str) else ""
    failure_class = facts.get("failure_class")
    fc_s = failure_class if isinstance(failure_class, str) else ""
    rule_part = _signature_rule_ids(andon)
    raw = f"{cause}|{failed_s}|{rule_part}|{fc_s}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def failed_step(andon: AndonRecord) -> str | None:
    facts = andon.facts or {}
    failed = facts.get("failed_step")
    if isinstance(failed, str) and failed:
        return failed
    if not facts and andon.step not in {"observe", "repair"}:
        return andon.step if andon.step else None
    return None


def redesign_options(step_id: str) -> list[str]:
    """``["redesign"]`` when ``step_id`` belongs to a phase after the design phase, else ``[]``."""
    from issuesmith.config import get_config
    from issuesmith.projection import phase_for_step

    cfg = get_config()
    design = cfg.design_phase()
    if design is None:
        return []
    phase = phase_for_step(step_id, cfg)
    if phase is None:
        return []
    names = [p.name for p in cfg.phases]
    if names.index(phase) > names.index(design.name):
        return ["redesign"]
    return []


_DOCUMENTED_ACTIONS = (
    "resume",
    "reject",
    "redesign",
    "split",
    "design_changed",
    "premise_confirmed",
)


def _is_documented_action(action: str) -> bool:
    if action in _DOCUMENTED_ACTIONS:
        return True
    if action.startswith("resume_from_"):
        return bool(action[len("resume_from_") :])
    if action.startswith("widen:"):
        return any(p.strip() for p in action[len("widen:") :].split(","))
    return False


def _check_answer_action(target: AndonRecord, action: str) -> None:
    """Refuse an action that is neither offered, documented, nor an auto-answer rule's."""
    if action in target.options or _is_documented_action(action):
        return
    from issuesmith.config import get_config

    for rule in get_config().andon.auto_answer:
        if rule.action == action and _andon_matches_rule(target, rule):
            return
    offered = answer_actions(target)
    if any(entry.get("action") == action for entry in offered):
        return
    raise InvalidValueError(
        f"action {action!r} is not offered for andon {target.id}",
        hint=(
            "offered actions: "
            + ", ".join(str(e.get("action")) for e in offered)
            + "; documented forms: resume, resume_from_<step>, widen:<files>, reject,"
            " redesign, split, design_changed, premise_confirmed"
        ),
    )


def _parse_action_string(action: str, andon: AndonRecord) -> dict[str, Any]:
    entry: dict[str, Any] = {"action": action, "source": "options"}
    if action.startswith("resume_from_"):
        from_step = action[len("resume_from_") :]
        entry.update(op="resume", from_step=from_step, force=True)
    elif action == "resume":
        entry.update(op="resume", from_step=andon.step, force=False)
    elif action == "premise_confirmed":
        entry.update(op="resume", from_step=andon.step, force=True)
    elif action.startswith("widen:"):
        paths = [p.strip() for p in action[len("widen:") :].split(",") if p.strip()]
        entry.update(op="widen", paths=paths)
    elif action == "redesign":
        entry.update(op="redesign")
    elif action == "design_changed":
        entry.update(op="rebuild")
    elif action == "reject":
        entry.update(op="record")
    else:
        entry.update(op="record")
    return entry


def _widen_resume_step(id_step: str, andon: AndonRecord | None) -> str:
    """Step to resume after ``widen:``: the failed step for a repair andon."""
    if id_step == "repair" and andon is not None:
        failed = failed_step(andon)
        if failed:
            return failed
    return id_step


def _resume_target(
    andon_id: str, action: str, andon: AndonRecord | None = None
) -> tuple[int, str] | None:
    try:
        parts = andon_id.split(":")
        if len(parts) < 3:
            return None
        issue_num = int(parts[1])
        step = parts[2]
    except Exception:
        return None
    if action.startswith("widen:"):
        return issue_num, _widen_resume_step(step, andon)
    if action == "resume":
        return issue_num, step
    if action == "premise_confirmed":
        return issue_num, step
    if action.startswith("resume_from_"):
        from_step = action[len("resume_from_") :]
        if from_step:
            return issue_num, from_step
    return None


def _root_resume_step(blockers: list[Any]) -> str | None:
    """``step_name`` of the first blocker that did not fail only through a dependency."""
    for b in blockers:
        if b.status != "dep_failed":
            return b.step_name
    return None


def _widen_redirect(
    step: str,
    blockers: list[Any] | None,
    blockers_of: Callable[[str], list[Any] | None],
) -> tuple[str, bool] | None:
    """``(from_step, force)`` for a ``widen:`` answer, or None when it would be refused."""
    if not blockers:
        return step, False
    root = _root_resume_step(blockers)
    if root is None or blockers_of(root):
        return None
    return root, True


def widen_resume_step(andon: AndonRecord) -> str | None:
    """Step a ``widen:`` answer on ``andon`` resumes from, or None when it would be refused."""
    step = _widen_resume_step(andon.step, andon)
    plan = _widen_redirect(
        step,
        resume_blockers(andon.issue, step),
        lambda s: resume_blockers(andon.issue, s),
    )
    return plan[0] if plan is not None else None


def _actions_after_resume_blockers(
    andon: AndonRecord, actions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    blocker_cache: dict[str, list[Any] | None] = {}

    def _cached_blockers(step_name: str) -> list[Any] | None:
        if step_name not in blocker_cache:
            blocker_cache[step_name] = resume_blockers(andon.issue, step_name)
        return blocker_cache[step_name]

    known_actions = {str(a.get("action")) for a in actions if a.get("action")}
    adjusted: list[dict[str, Any]] = []
    for entry in actions:
        if entry.get("op") == "widen":
            target = _resume_target(andon.id, str(entry.get("action") or ""), andon)
            if target is not None:
                step_name = target[1]
                if _widen_redirect(
                    step_name, _cached_blockers(step_name), _cached_blockers
                ) is None:
                    continue
            adjusted.append(entry)
            continue
        if entry.get("op") != "resume":
            adjusted.append(entry)
            continue
        from_step = entry.get("from_step")
        if not isinstance(from_step, str) or not from_step:
            adjusted.append(entry)
            continue
        blockers = _cached_blockers(from_step)
        if blockers is None or not blockers:
            adjusted.append(entry)
            continue
        root = _root_resume_step(blockers)
        if root is None:
            continue
        replacement = f"resume_from_{root}"
        original_action = entry.get("action")
        if replacement == original_action:
            adjusted.append(entry)
            continue
        if replacement in known_actions:
            continue
        new_entry = {
            **_parse_action_string(replacement, andon),
            "source": entry.get("source"),
        }
        adjusted.append(new_entry)
        known_actions.add(replacement)
    return adjusted


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _edited_after(raised_at: str | None, edited_at: str | None) -> bool:
    raised = _parse_iso_utc(raised_at)
    edited = _parse_iso_utc(edited_at)
    if raised is None or edited is None:
        return False
    return edited > raised


def _prior_agent_answers(comments: list[dict], andon_id: str, stop_before_index: int) -> int:
    count = 0
    for i, comment in enumerate(comments):
        if i >= stop_before_index:
            break
        body = str(comment.get("body") or "")
        parsed = _parse_answer_comment(body)
        if parsed is None:
            continue
        answered_id, _action = parsed
        if answered_id != andon_id:
            continue
        tag = _ANSWERED_BY_TAG_RE.search(body)
        if tag is not None and tag.group(1).strip() == "agent":
            count += 1
    return count


_ISSUE_LAST_EDITED_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){"
    "repository(owner:$owner,name:$name){issue(number:$number){lastEditedAt}}}"
)


def issue_body_edited_at(client: Any, issue_number: int) -> str | None:
    graphql = getattr(client, "graphql", None)
    if graphql is None:
        return None
    from issuesmith.config import get_config

    repo = get_config().repo
    parts = repo.split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        logger.warning("issue_body_edited_at: invalid repo %r", repo)
        return None
    owner, name = parts
    try:
        data = graphql(
            _ISSUE_LAST_EDITED_QUERY,
            {"owner": owner, "name": name, "number": issue_number},
        )
    except Exception:
        logger.warning(
            "issue_body_edited_at: GraphQL failed for issue #%s",
            issue_number,
            exc_info=True,
        )
        return None
    if not isinstance(data, Mapping):
        return None
    repository = data.get("repository")
    if not isinstance(repository, Mapping):
        return None
    issue = repository.get("issue")
    if not isinstance(issue, Mapping):
        return None
    last = issue.get("lastEditedAt")
    if not isinstance(last, str) or not last:
        return None
    return last


def _repair_limit_resume_step(step_id: str) -> str | None:
    """Nearest upstream step that runs a code-writing order (has a template)."""
    from issuesmith.config import get_config
    from issuesmith.queue import step_before

    steps = get_config().steps
    seen: set[str] = set()
    current = step_before(step_id)
    while current and current not in seen:
        seen.add(current)
        cfg = steps.get(current)
        if cfg is None:
            return None
        if getattr(cfg, "template", None):
            return current
        current = step_before(current)
    return None


def answer_actions(
    andon: AndonRecord,
    *,
    prior_reruns: int = 0,
    repeats: int = 0,
    design_state: str | None = None,
    raised_at: str | None = None,
    issue_edited_at: str | None = None,
    prior_agent_answers: int = 0,
) -> list[dict[str, Any]]:
    if design_state in ("mismatch", "invalid"):
        # Every resume is refused while the design differs; the rebuild deletes a
        # remote branch, so agents never answer it.
        return [
            {
                **_parse_action_string("design_changed", andon),
                "source": "default",
                "agent_may_answer": False,
            }
        ]
    auto_max = _AUTO_RERUN_MAX
    step_s = failed_step(andon)
    cause = classify_cause(andon)
    actions: list[dict[str, Any]] = []
    resume_step_action = f"resume_from_{step_s}" if step_s else None

    target = (
        _repair_limit_resume_step(step_s)
        if repeats == 0 and step_s and andon.facts.get("trigger") == "repair_limit"
        else None
    )
    if repeats == 0 and step_s:
        resume_default = f"resume_from_{step_s}"
        if target:
            target_default = f"resume_from_{target}"
            if target_default not in andon.options:
                actions.append({**_parse_action_string(target_default, andon), "source": "default"})
            if resume_default not in andon.options:
                actions.append({**_parse_action_string(resume_default, andon), "source": "repeated"})
        elif resume_default not in andon.options:
            actions.append({**_parse_action_string(resume_default, andon), "source": "default"})
    elif repeats == 1 and step_s:
        from issuesmith.queue import step_before

        prev = step_before(step_s)
        if prev:
            before_default = f"resume_from_{prev}"
            if before_default not in andon.options:
                actions.append({**_parse_action_string(before_default, andon), "source": "default"})
        if resume_step_action and resume_step_action not in andon.options:
            actions.append({**_parse_action_string(resume_step_action, andon), "source": "repeated"})
    elif repeats >= 2 and step_s:
        if resume_step_action and resume_step_action not in andon.options:
            actions.append({**_parse_action_string(resume_step_action, andon), "source": "repeated"})

    for opt in andon.options:
        actions.append(_parse_action_string(opt, andon))
    if not andon.options:
        actions.append({**_parse_action_string("reject", andon), "source": "default"})

    actions = _actions_after_resume_blockers(andon, actions)

    # A review that still rejects after the last repair means the implementer and
    # the reviewer disagree about the Issue, so no resume is the default.
    no_default_resume = andon.facts.get("trigger") == "repair_limit" and cause == "review_failed"
    if no_default_resume:
        for entry in actions:
            if entry.get("op") == "resume" and entry.get("source") == "default":
                entry["source"] = "repeated"

    model_unavailable = _has_model_unavailable(andon)
    if model_unavailable:
        # Rerunning cannot help until the engine setting changes.
        for entry in actions:
            if entry.get("op") == "resume" and entry.get("source") == "default":
                entry["source"] = "repeated"

    for entry in actions:
        op = entry.get("op")
        from_step = entry.get("from_step")
        may = (
            op == "resume"
            and from_step == step_s
            and cause in ("transient", "contention")
            and prior_reruns < auto_max
            and repeats == 0
        )
        entry["agent_may_answer"] = bool(may) if step_s else False
        # redesign discards an accepted design, so agents never answer it.
        if op == "redesign":
            entry["agent_may_answer"] = False
        if no_default_resume or model_unavailable:
            entry["agent_may_answer"] = False

    from issuesmith.config import get_config

    if get_config().andon.agent_answer.after_issue_edit:
        may_issue_edit = (
            cause == "issue_design"
            and "edit_issue" in fix_kinds_for(andon, actions, cause=cause)
            and _edited_after(raised_at, issue_edited_at)
            and prior_agent_answers == 0
            and step_s
        )
        if may_issue_edit:
            resume_default_action = f"resume_from_{target or step_s}"
            for entry in actions:
                if (
                    repeats == 0
                    and entry.get("source") == "default"
                    and entry.get("op") == "resume"
                    and entry.get("action") == resume_default_action
                ):
                    entry["agent_may_answer"] = True
                    break
    if andon.rule_id == "design.not_needed":
        # Whether the work is needed is a person's decision, never an agent's.
        for entry in actions:
            entry["agent_may_answer"] = False
    return actions


def fix_kinds_for(andon: AndonRecord, actions: list[dict[str, Any]], cause: str | None = None) -> list[str]:
    if any(a.get("agent_may_answer") for a in actions):
        return []
    cause = cause if cause is not None else classify_cause(andon)
    mapping: dict[str, list[str]] = {
        "issue_design": ["edit_issue"],
        "base_failure": ["fix_line"],
        "environment": ["clean_env"],
        "line_defect": ["fix_line"],
        "review_failed": ["edit_issue", "review_override"],
        "unknown": ["diagnose"],
        "transient": ["diagnose"],
        "contention": ["diagnose"],
    }
    return list(mapping.get(cause, ["diagnose"]))


@dataclass
class AndonRecord:
    id: str
    kind: str  # "decision" | "blocked" | "broken"
    issue: int
    step: str
    summary: str
    evidence: str = ""
    options: list[str] = field(default_factory=list)
    default: str = ""
    mention: str = ""
    rule_id: str = ""
    namespace: str = ""
    facts: dict[str, Any] = field(default_factory=dict)
    incident: str = ""

    def __post_init__(self) -> None:
        check_andon_kind(self.kind)


@dataclass
class AutoAnswerPlan:
    answers: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)


@runtime_checkable
class AndonSink(Protocol):
    def emit(self, andon: AndonRecord) -> None: ...


# ---------------------------------------------------------------------------
# Serialize / parse
# ---------------------------------------------------------------------------

_FENCE_OPEN = "```andon"
_FENCE_CLOSE = "```"
_FENCE_CLOSE_LINE = re.compile(r"^```[ \t]*$", re.MULTILINE)


def _find_fence_close(text: str, inner_start: int) -> int:
    match = _FENCE_CLOSE_LINE.search(text, inner_start)
    if match is None:
        return -1
    return match.start()


def andon_namespace(andon: AndonRecord) -> str:
    """Effective label namespace for an andon (empty means configured issuesmith namespace)."""
    return andon.namespace or _ns()


def to_comment(
    andon: AndonRecord,
    *,
    prior_reruns: int = 0,
    repeats: int = 0,
    last_action: str = "",
) -> str:
    prefix = ""
    if repeats >= 1:
        from issuesmith.config import get_config

        lang = get_config().language
        action_s = last_action or "resume"
        if repeats == 1:
            defaults = [
                a for a in answer_actions(andon, prior_reruns=prior_reruns, repeats=repeats)
                if a.get("source") == "default" and a.get("op") == "resume"
            ]
            if defaults:
                recommended = str(defaults[0].get("action") or "")
                prefix = lang.message(
                    "andon.repeated_previous",
                    action=action_s,
                    recommended=recommended,
                ) + "\n"
            else:
                prefix = lang.message(
                    "andon.repeated_no_default",
                    count=repeats,
                    action=action_s,
                ) + "\n"
        else:
            prefix = lang.message(
                "andon.repeated_no_default",
                count=repeats,
                action=action_s,
            ) + "\n"

    data = asdict(andon)
    if not data.get("namespace"):
        data.pop("namespace", None)
    if not data.get("incident"):
        data.pop("incident", None)
    if not data.get("facts"):
        data.pop("facts", None)
    if data.get("facts"):
        cause = classify_cause(andon)
        actions = answer_actions(andon, prior_reruns=prior_reruns, repeats=repeats)
        data["cause"] = cause
        data["fix_kinds"] = fix_kinds_for(andon, actions, cause=cause)
        data["prior_reruns"] = prior_reruns
        data["repeated"] = repeats >= 1
        data["actions"] = actions
    body = yaml.dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return f"{prefix}{_FENCE_OPEN}\n{body}{_FENCE_CLOSE}\n"


def from_comment(text: str) -> AndonRecord | None:
    """Parse first andon block from a comment body; return None if absent."""
    start = text.find(_FENCE_OPEN)
    if start == -1:
        return None
    inner_start = start + len(_FENCE_OPEN)
    # skip newline after opening fence
    if inner_start < len(text) and text[inner_start] == "\n":
        inner_start += 1
    end = _find_fence_close(text, inner_start)
    if end == -1:
        return None
    raw = text[inner_start:end]
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    if "kind" in data and str(data["kind"]) not in ANDON_KINDS:
        logger.warning(
            "skipping andon comment with unknown kind %r (andon id %s, issue %s)",
            str(data["kind"]),
            data.get("id"),
            data.get("issue"),
        )
        return None
    try:
        return AndonRecord(
            id=str(data["id"]),
            kind=str(data["kind"]),
            issue=int(data["issue"]),
            step=str(data["step"]),
            summary=str(data["summary"]),
            evidence=str(data.get("evidence") or ""),
            options=list(data.get("options") or []),
            default=str(data.get("default") or ""),
            mention=str(data.get("mention") or ""),
            rule_id=str(data.get("rule_id") or ""),
            namespace=str(data.get("namespace") or ""),
            facts=_normalize_facts(data.get("facts")),
            incident=str(data.get("incident") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return None


_NOTE_MARKER = "<!-- andon-note -->"
_NOTE_FENCE_OPEN = "```andon-note"
_ANSWER_MARKER = "<!-- andon-answer -->"
# The id marker keeps answers parseable whatever the language pack's wording is;
# the second alternative matches answers posted before the id marker existed.
_ANSWER_RE = re.compile(
    r"<!-- andon-answer -->\s*\n"
    r"(?:<!-- andon-answer-id: (\S+) -->|andon `([^`]+)` answered:)"
)
_ANSWER_ACTION_RE = re.compile(r"<!-- andon-answer-action: (.+?) -->")
_ANSWERED_BY_TAG_RE = re.compile(r"<!-- andon-answered-by: (.+?) -->")
_ANSWERED_BY_RE = re.compile(r"^(?:human|agent|rule:.+|observe)$")
_VIA_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_VIA_JOB_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _andon_kind_of(body: str) -> CommentKind | None:
    """Classify a comment body by the andon formats owned by this module."""
    if from_comment(body) is not None:
        return CommentKind.ANDON_RECORD
    if _ANSWER_RE.search(body) is not None:
        return CommentKind.ANDON_ANSWER
    if _NOTE_MARKER in body:
        return CommentKind.ANDON_NOTE
    return None


def trusted_andon_comments(
    client: Any, issue_number: int, comments: list[dict] | None = None
) -> TrustedComments:
    """Return the comments of an Issue without andon markers from untrusted authors.

    Fetches the comments when ``comments`` is ``None``.
    """
    if comments is None:
        comments = list(client.get_issue_comments(issue_number))
    return trusted_comments(client, issue_number, list(comments), kind_of=_andon_kind_of)


def _answer_comment(andon_id: str, action: str, answered_by: str) -> str:
    from issuesmith.config import get_config

    text = get_config().language.message("andon.answered", andon_id=andon_id, action=action)
    return (
        f"{_ANSWER_MARKER}\n"
        f"<!-- andon-answer-id: {andon_id} -->\n"
        f"<!-- andon-answer-action: {action} -->\n"
        f"<!-- andon-answered-by: {answered_by} -->\n"
        f"{text}\n"
    )


def _parse_answer_comment(body: str) -> tuple[str, str | None] | None:
    m = _ANSWER_RE.search(body)
    if m is None:
        return None
    andon_id = m.group(1) or m.group(2)
    if not andon_id:
        return None
    action_m = _ANSWER_ACTION_RE.search(body)
    action = action_m.group(1).strip() if action_m else None
    return andon_id, action


def answer_from_comment(text: str) -> tuple[str, str | None] | None:
    """Return ``(andon_id, action)`` when ``text`` is an andon answer comment."""
    return _parse_answer_comment(text)


def answer_ends_run(action: str | None) -> bool:
    """True when answering with ``action`` ends the Issue's DAG or starts a new run."""
    if not action:
        return False
    return (
        action
        in ("reject", "resume", "redesign", "design_changed")
        or action.startswith("resume_from_")
        or action.startswith("widen:")
    )


def premise_confirmed(comments: list[dict], issue: int, step: str) -> bool:
    """True when the last answer for this issue's ``step`` andon is ``premise_confirmed``."""
    last: str | None = None
    for comment in comments:
        ans = _parse_answer_comment(str(comment.get("body") or ""))
        if ans is None:
            continue
        andon_id, action = ans
        parts = andon_id.split(":")
        if len(parts) < 3 or parts[2] != step:
            continue
        try:
            if int(parts[1]) != int(issue):
                continue
        except ValueError:
            continue
        last = action
    return last == "premise_confirmed"


def _action_is_resume(action: str | None) -> bool:
    if not action:
        return False
    return action in ("resume", "design_changed", "premise_confirmed") or action.startswith(
        "resume_from_"
    )


def _rerun_history(
    comments: list[dict],
    *,
    andon: AndonRecord,
    stop_before_index: int | None = None,
) -> tuple[int, int, str]:
    """Return (prior_reruns, repeats, last_action) from Issue comments before this andon."""
    step_s = failed_step(andon)
    rule_id = andon.rule_id
    prior = 0
    if step_s:
        target_action = f"resume_from_{step_s}"
        for index, comment in enumerate(comments):
            if stop_before_index is not None and index >= stop_before_index:
                break
            body = str(comment.get("body") or "")
            ans = _parse_answer_comment(body)
            if ans is not None:
                _, action = ans
                if action == target_action:
                    prior += 1

    if not step_s or not rule_id:
        return prior, 0, ""

    open_entries: list[AndonRecord] = []
    completed: list[tuple[AndonRecord, str | None]] = []
    limit = len(comments) if stop_before_index is None else stop_before_index
    for index in range(limit):
        comment = comments[index]
        body = str(comment.get("body") or "")
        parsed = from_comment(body)
        if parsed is not None:
            open_entries.append(parsed)
            continue
        ans = _parse_answer_comment(body)
        if ans is not None:
            andon_id, action = ans
            for i in range(len(open_entries) - 1, -1, -1):
                if open_entries[i].id == andon_id:
                    completed.append((open_entries.pop(i), action))
                    break

    repeats = 0
    last_action = ""
    for prev_andon, action in reversed(completed):
        if failed_step(prev_andon) != step_s or prev_andon.rule_id != rule_id:
            break
        if not _action_is_resume(action):
            break
        repeats += 1
        if repeats == 1:
            last_action = action or ""
    return prior, repeats, last_action


def _note_comment(andon_id: str, key: str, value: str) -> str:
    data = {"id": andon_id, "key": key, "value": value}
    body = yaml.dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return f"{_NOTE_MARKER}\n{_NOTE_FENCE_OPEN}\n{body}{_FENCE_CLOSE}\n"


def _parse_note(text: str) -> tuple[str, str, str] | None:
    """Return (id, key, value) from a note comment body; None if it is not one."""
    if _NOTE_MARKER not in text:
        return None
    start = text.find(_NOTE_FENCE_OPEN + "\n")
    if start == -1:
        return None
    inner_start = start + len(_NOTE_FENCE_OPEN) + 1
    end = _find_fence_close(text, inner_start)
    if end == -1:
        return None
    try:
        # BaseLoader keeps every scalar a string (timestamps stay verbatim).
        data = yaml.load(text[inner_start:end], Loader=yaml.BaseLoader)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    andon_id, key, value = data.get("id"), data.get("key"), data.get("value")
    if not isinstance(andon_id, str) or not isinstance(key, str) or not key:
        return None
    return andon_id, key, value if isinstance(value, str) else ""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _ns() -> str:
    from issuesmith.config import get_config
    return get_config().label_namespace


def _andon_label_kinds() -> list[str]:
    return list(ANDON_KINDS)


def project_issue(
    client: Any, issue_number: int, change: Callable[[IssueState], IssueState]
) -> tuple[list[str], list[str]]:
    """Apply a state change to an Issue's labels through ``ops/labels.project_issue``."""
    from issuesmith.ops import labels as labels_mod

    return labels_mod.project_issue(client, issue_number, change)


def _with_andon(kind: str) -> Callable[[IssueState], IssueState]:
    return lambda st: replace(st, andon_kinds=st.andon_kinds | {kind})


def _open_kinds_after(
    comments: list[dict], answered_id: str, namespace: str
) -> frozenset[str]:
    """Kinds of the unanswered andons of `namespace` on the Issue, leaving out `answered_id`."""
    return frozenset(
        e.andon.kind
        for e in _fold_open_entries(comments)
        if e.andon.id != answered_id and andon_namespace(e.andon) == namespace
    )


def iter_open_andon_issues(client: Any) -> Iterator[dict]:
    """Yield open Issues that carry at least one andon-* attention label."""
    ns = _ns()
    seen: set[int] = set()
    for kind in _andon_label_kinds():
        label = f"{ns}:andon-{kind}"
        for issue in client.list_issues(label=label, state="open"):
            num = issue["number"]
            if num not in seen:
                seen.add(num)
                yield issue


@dataclass
class _OpenEntry:
    andon: AndonRecord
    raised_at: str
    comment_index: int = -1
    notes: dict[str, str] = field(default_factory=dict)


def open_andon_kinds(comments: list[dict]) -> frozenset[str]:
    """Kinds of the andons on an Issue that have no answer yet."""
    return frozenset(e.andon.kind for e in _fold_open_entries(comments))


def _fold_open_entries(comments: list[dict]) -> list[_OpenEntry]:
    entries: list[_OpenEntry] = []
    for comment_index, comment in enumerate(comments):
        body = str(comment.get("body") or "")
        parsed = from_comment(body)
        if parsed is not None:
            entries.append(
                _OpenEntry(
                    parsed,
                    str(comment.get("created_at") or ""),
                    comment_index=comment_index,
                )
            )
            continue
        m = _ANSWER_RE.search(body)
        if m is not None:
            answered_id = m.group(1) or m.group(2)
            entries = [e for e in entries if e.andon.id != answered_id]
            continue
        note_data = _parse_note(body)
        if note_data is not None:
            note_id, key, value = note_data
            for e in entries:
                if e.andon.id == note_id:
                    e.notes[key] = value
    return entries


def _iter_open_entries(client: Any) -> Iterator[_OpenEntry]:
    """Yield unanswered andons of open andon Issues, fetching each Issue's comments once."""
    for issue in iter_open_andon_issues(client):
        trust = trusted_andon_comments(client, issue["number"])
        if trust.trust_blocked:
            continue
        yield from _fold_open_entries(list(trust.comments))


def _enrich_andon_record(
    andon: AndonRecord,
    comments: list[dict],
    *,
    comment_index: int,
    design_state: str | None = None,
    raised_at: str | None = None,
    issue_edited_at: str | None = None,
) -> dict[str, Any]:
    prior, repeats, _last_action = _rerun_history(
        comments,
        andon=andon,
        stop_before_index=comment_index,
    )
    prior_agent = _prior_agent_answers(comments, andon.id, comment_index)
    cause = classify_cause(andon)
    actions = answer_actions(
        andon,
        prior_reruns=prior,
        repeats=repeats,
        design_state=design_state,
        raised_at=raised_at,
        issue_edited_at=issue_edited_at,
        prior_agent_answers=prior_agent,
    )
    return {
        **asdict(andon),
        "cause": cause,
        "fix_kinds": fix_kinds_for(andon, actions, cause=cause),
        "prior_reruns": prior,
        "repeated": repeats >= 1,
        "actions": actions,
    }


def _validate_answered_by(value: str) -> str:
    if not _ANSWERED_BY_RE.fullmatch(value):
        raise ValueError(f"invalid answered_by: {value!r}")
    return value


def _validate_via(value: str) -> str:
    if value and not _VIA_RE.fullmatch(value):
        raise ValueError(f"invalid via: {value!r}")
    return value


def _validate_via_job(value: str) -> str:
    if value and not _VIA_JOB_RE.fullmatch(value):
        raise ValueError(f"invalid via_job: {value!r}")
    return value


def _open_incident(comments: list[dict], andon_id: str) -> str:
    matching = [e for e in _fold_open_entries(comments) if e.andon.id == andon_id]
    if not matching:
        return ""
    return matching[-1].andon.incident or ""


@dataclass
class _Posted:
    andon: AndonRecord
    repeats: int
    superseded: AndonRecord | None


def _andon_raised_fields(andon: AndonRecord) -> dict[str, Any]:
    out: dict[str, Any] = {
        "rule_ids": _rule_ids_from_andon(andon),
        "cause": classify_cause(andon),
    }
    facts = andon.facts or {}
    trigger = facts.get("trigger")
    if isinstance(trigger, str) and trigger:
        out["trigger"] = trigger
    step_failed = failed_step(andon)
    if step_failed:
        out["failed_step"] = step_failed
    return out


def _write_metrics(
    path: Path,
    event: str,
    andon: AndonRecord,
    extra: dict[str, Any] | None = None,
) -> None:
    from issuesmith.metrics_events import append_event

    row: dict[str, str | int] = {
        "event": event,
        "andon_id": andon.id,
        "issue": andon.issue,
        "step": andon.step,
        "kind": andon.kind,
    }
    if extra:
        row.update(extra)
    append_event(path, row)


def _resume_hook_failure_message(step: str, issue_num: int, exc: BaseException) -> str:
    return f"resume from {step} for #{issue_num} raised {type(exc).__name__}: {exc}"


def _resume_hook_rc_failure_message(step: str, issue_num: int, rc: int) -> str:
    return f"resume from {step} for #{issue_num} returned {rc}"


def _close_rejected(client: Any, andon: AndonRecord) -> None:
    """Best-effort cleanup after answering ``reject``: close PR, labels, queue, Issue."""
    issue_num = andon.issue
    andon_id = andon.id

    pr: int | None = None
    try:
        from issuesmith.queue import open_pr_issue_refs

        for linked_issue, pr_num in open_pr_issue_refs(client):
            if linked_issue == issue_num:
                pr = pr_num
                break
    except Exception:
        logger.warning(
            "reject cleanup: could not list open PRs for issue #%s (%s); "
            "verify and manually close any open PR for this issue",
            issue_num,
            andon_id,
            exc_info=True,
        )

    if pr is not None:
        try:
            client.issue_comment(
                pr,
                f"Closed: andon `{andon_id}` was answered `reject`.",
            )
            from issuesmith.forge_api import api_request

            api_request(client, f"pulls/{pr}", method="PATCH", fields={"state": "closed"})
        except Exception:
            logger.warning(
                "reject cleanup: failed to close PR #%s for issue #%s (%s); "
                "manually close PR #%s",
                pr,
                issue_num,
                andon_id,
                pr,
                exc_info=True,
            )

    try:

        def change(st: IssueState) -> IssueState:
            cleared_phases = {k: v for k, v in st.phases.items() if v != "running"}
            st = replace(st, phases=cleared_phases)
            return replace(st, andon_kinds=frozenset())

        project_issue(client, issue_num, change)
    except Exception:
        logger.warning(
            "reject cleanup: failed to project labels for issue #%s (%s); "
            "run `issuesmith labels reset %s` to fix labels",
            issue_num,
            andon_id,
            issue_num,
            exc_info=True,
        )

    try:
        QueueStore().drop_stopped_issue(issue_num, f"rejected: andon {andon_id}")
    except Exception:
        logger.warning(
            "reject cleanup: failed to drop issue #%s from queue (%s); "
            "remove any queue request for this issue from queue state",
            issue_num,
            andon_id,
            exc_info=True,
        )

    try:
        client.issue_close(issue_num, reason="not_planned")
    except Exception:
        logger.warning(
            "reject cleanup: failed to close issue #%s (%s); "
            "manually close the issue as not planned",
            issue_num,
            andon_id,
            exc_info=True,
        )


def _ghdag_redispatch(cfg: Any, issue: int, handler: str, reason: str) -> int:
    """``ghdag trigger --redispatch`` against the line's workflows and exec.jsonl."""
    import subprocess

    from issuesmith.ghdag_trigger import ghdag_trigger_command

    argv, cwd = ghdag_trigger_command(cfg, issue, handler, redispatch_reason=reason)
    proc = subprocess.run(argv, cwd=cwd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        logger.warning(
            "redesign: ghdag redispatch failed for #%s handler=%s rc=%s: %s",
            issue,
            handler,
            proc.returncode,
            (proc.stderr or proc.stdout).strip()[-500:],
        )
    return int(proc.returncode)


def _redesign(
    client: Any, andon_id: str, issue_num: int, steps: Collection[str]
) -> str | None:
    """Start a new design generation; drop design and later phase labels first."""
    from issuesmith.config import get_config

    cfg = get_config()
    design = cfg.design_phase()
    if design is None:
        return "redesign: no design phase configured"
    if not any(redesign_options(s) for s in steps if s):
        step = next((s for s in steps if s), "")
        return f"redesign: step {step} is not after the design phase"

    names = [p.name for p in cfg.phases]
    dropped = set(names[names.index(design.name) :])

    def change(st: IssueState) -> IssueState:
        return replace(st, phases={k: v for k, v in st.phases.items() if k not in dropped})

    try:
        QueueStore().remove_in_flight(issue_num)
        project_issue(client, issue_num, change)
        rc = _ghdag_redispatch(cfg, issue_num, design.handler, f"andon redesign {andon_id}")
    except Exception as exc:
        return _resume_hook_failure_message(design.name, issue_num, exc)
    if rc != 0:
        return _resume_hook_rc_failure_message(design.name, issue_num, rc)
    return None


def _call_resume_hook(
    client: Any,
    andon_id: str,
    action: str,
    andon: AndonRecord | None = None,
    *,
    widen_plan: tuple[str, bool] | None = None,
) -> str | None:
    """Handle post-answer hooks for 'resume', 'widen:<files>' and 'redesign' actions.

    - resume: call resume() directly
    - widen:<files>: update allow_paths in issue body and call resume()
    - redesign: start a new generation of the design phase
    - design_changed: rebuild_from_p0() (delete worktree and branch, resume from prepare)
    - other actions: no-op

    Returns a one-line failure reason when resume / resume_from_* / widen: /
    redesign / design_changed fails, else None.
    """
    try:
        parts = andon_id.split(":")
        # format: <workflow>:<issue>:<step>:<gen>
        if len(parts) < 3:
            return None
        issue_num = int(parts[1])
        step = parts[2]
    except Exception:
        return None

    if action == "resume":
        try:
            rc = resume(issue_num, from_step=step)
        except Exception as exc:
            return _resume_hook_failure_message(step, issue_num, exc)
        if rc != 0:
            return _resume_hook_rc_failure_message(step, issue_num, rc)
        return None

    if action == "premise_confirmed":
        try:
            rc = resume(issue_num, from_step=step, force=True)
        except Exception as exc:
            return _resume_hook_failure_message(step, issue_num, exc)
        if rc != 0:
            return _resume_hook_rc_failure_message(step, issue_num, rc)
        return None

    if action.startswith("resume_from_"):
        from_step = action[len("resume_from_") :]
        if from_step:
            try:
                rc = resume(issue_num, from_step=from_step, force=True)
            except Exception as exc:
                return _resume_hook_failure_message(from_step, issue_num, exc)
            if rc != 0:
                return _resume_hook_rc_failure_message(from_step, issue_num, rc)
        return None

    if action.startswith("widen:"):
        files_str = action[len("widen:"):]
        new_files = [f.strip() for f in files_str.split(",") if f.strip()]
        if widen_plan is None:
            wstep = _widen_resume_step(step, andon)
            widen_plan = _widen_redirect(
                wstep,
                resume_blockers(issue_num, wstep),
                lambda s: resume_blockers(issue_num, s),
            )
            if widen_plan is None:
                return format_blockers_message(
                    issue_num, wstep, resume_blockers(issue_num, wstep) or []
                ).splitlines()[0]
        return _handle_widen_action(
            client, issue_num, widen_plan[0], new_files, force=widen_plan[1]
        )

    if action == "redesign":
        origin = failed_step(andon) if andon is not None else None
        return _redesign(client, andon_id, issue_num, [step, origin or ""])

    if action == "design_changed":
        try:
            rc = rebuild_from_p0(issue_num)
        except Exception as exc:
            return f"rebuild for #{issue_num} raised {type(exc).__name__}: {exc}"
        if rc != 0:
            return f"rebuild for #{issue_num} returned {rc}"
        return None

    return None


def _handle_widen_action(
    client: Any,
    issue_num: int,
    step: str,
    new_files: list[str],
    *,
    force: bool = False,
) -> str | None:
    """Update allow_paths in issue body with new_files and call resume().

    Returns None when the body was updated and resume returned 0, else a one-line reason.
    """
    try:
        data = client.issue_get(issue_num, fields=["body"])
        body = str(data.get("body") or "") if isinstance(data, dict) else ""
    except Exception as exc:
        return f"widen for #{issue_num}: could not read the Issue body ({type(exc).__name__}: {exc})"

    if not body:
        return f"widen for #{issue_num}: the Issue body is empty"

    from issuesmith.body_editor import replace_allow_paths
    from issuesmith.config import get_config

    # Parse existing allow_paths
    existing: list[str] = []
    try:
        import re as _re

        import yaml as _yaml
        m = _re.search(r"^```yaml\n(.*?)\n```", body, _re.DOTALL | _re.MULTILINE)
        if m:
            data_yaml = _yaml.safe_load(m.group(1))
            if isinstance(data_yaml, dict) and "allow_paths" in data_yaml:
                existing = list(data_yaml["allow_paths"]) if isinstance(data_yaml["allow_paths"], list) else []
    except _yaml.YAMLError as exc:
        logger.warning(
            "widen: could not parse allow_paths yaml for issue #%s (%s); merging into an empty list",
            issue_num,
            exc,
        )

    # Merge without duplicates
    merged = list(existing)
    for f in new_files:
        if f not in merged:
            merged.append(f)

    new_body = replace_allow_paths(body, merged)
    if new_body is None:
        # No yaml block — post comment only, do not resume
        try:
            client.issue_comment(
                issue_num,
                "<!-- andon-widen-failed -->\n"
                + get_config().language.message("andon.widen_failed", files=new_files),
            )
        except Exception as exc:
            logger.warning(
                "widen: failed to post widen-failed comment on issue #%s (%s)",
                issue_num,
                exc,
            )
        return f"widen for #{issue_num}: no yaml metadata block in the Issue body"

    # Update issue body
    try:
        client.issue_update(issue_num, body=new_body)
    except Exception as exc:
        return f"widen for #{issue_num}: could not update the Issue body ({type(exc).__name__}: {exc})"

    # Call resume
    try:
        if force:
            rc = resume(issue_num, from_step=step, force=True)
        else:
            rc = resume(issue_num, from_step=step)
    except Exception as exc:
        logger.warning(
            "widen: resume of issue #%s from step %s failed (%s)",
            issue_num,
            step,
            exc,
        )
        return _resume_hook_failure_message(step, issue_num, exc)
    if rc != 0:
        return _resume_hook_rc_failure_message(step, issue_num, rc)
    return None


def _default_metrics_path() -> Path:
    from issuesmith.config import get_config
    return get_config().paths.metrics


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _find_andon_in_namespace(client: Any, andon_id: str, namespace: str) -> AndonRecord | None:
    for kind in _andon_label_kinds():
        label = f"{namespace}:andon-{kind}"
        for issue in client.list_issues(label=label, state="open"):
            trust = trusted_andon_comments(client, issue["number"])
            if trust.trust_blocked:
                continue
            for comment in trust.comments:
                parsed = from_comment(str(comment.get("body") or ""))
                if parsed is not None and parsed.id == andon_id:
                    return parsed
    return None


def _resolve_incident(andon: AndonRecord, *, task_uuid: str = "") -> str:
    if andon.incident:
        return andon.incident
    if task_uuid:
        return f"task:{task_uuid}"
    return f"andon:{andon.id}@{utc_ts()}"


def _post_andon_comment(
    client: Any,
    andon: AndonRecord,
    *,
    task_uuid: str = "",
) -> _Posted:
    fetch = getattr(client, "get_issue_comments", None)
    comments = list(trusted_andon_comments(client, andon.issue).comments) if callable(fetch) else []
    open_same_id = [e for e in _fold_open_entries(comments) if e.andon.id == andon.id]
    superseded = open_same_id[-1].andon if open_same_id else None
    prior, repeats, last_action = _rerun_history(comments, andon=andon)
    posted_andon = replace(andon, incident=_resolve_incident(andon, task_uuid=task_uuid))
    client.issue_comment(
        andon.issue,
        to_comment(
            posted_andon,
            prior_reruns=prior,
            repeats=repeats,
            last_action=last_action,
        ),
    )
    return _Posted(andon=posted_andon, repeats=repeats, superseded=superseded)


def _write_raise_metrics(path: Path, posted: _Posted) -> None:
    extra = _andon_raised_fields(posted.andon)
    if posted.andon.incident:
        extra["incident"] = posted.andon.incident
    extra["repeats"] = posted.repeats
    _write_metrics(path, "andon_raised", posted.andon, extra)
    if posted.superseded is None:
        return
    closed: dict[str, Any] = {"reason": "superseded"}
    if posted.superseded.incident:
        closed["incident"] = posted.superseded.incident
    _write_metrics(path, "andon_closed", posted.superseded, closed)


def _start_on_raise(path: Path, andon: AndonRecord) -> None:
    """Start the configured ``andon.on_raise`` command detached; never raises."""
    from issuesmith.config import get_config

    command = get_config().andon.on_raise
    if not command:
        return
    try:
        subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env.andon_hook_env(andon.id, andon.issue),
        )
    except OSError as exc:
        logger.warning("andon.on_raise command could not be started for %s: %s", andon.id, exc)
        _write_metrics(
            path, "andon_on_raise_failed", andon, {"error": f"{type(exc).__name__}: {exc}"}
        )


def raise_step_andon(
    client: Any,
    andon: AndonRecord,
    *,
    sinks: list[AndonSink] | None = None,
    metrics_path: Path | None = None,
) -> None:
    """Raise andon from a step process: comment, attention label, metrics only (no phase record)."""
    task_uuid = parent_uuid()
    posted = _post_andon_comment(client, andon, task_uuid=task_uuid)
    ns = andon_namespace(posted.andon)
    if ns != _ns():
        client.issue_update(
            posted.andon.issue,
            labels_add=[f"{ns}:andon-{posted.andon.kind}"],
        )
    else:
        from issuesmith.ops.labels import add_attention

        add_attention(client, posted.andon.issue, andon_kind=posted.andon.kind)
    for sink in sinks or []:
        sink.emit(posted.andon)
    path = metrics_path if metrics_path is not None else _default_metrics_path()
    _write_raise_metrics(path, posted)
    _start_on_raise(path, posted.andon)


def raise_andon(
    client: Any,
    andon: AndonRecord,
    *,
    sinks: list[AndonSink] | None = None,
    metrics_path: Path | None = None,
) -> None:
    """Post andon as Issue comment, project the attention label, emit to sinks, record metrics.

    A running phase owning ``andon.step`` stops running: its label is dropped.
    """
    from issuesmith.config import get_config
    from issuesmith.projection import phase_for_step

    posted = _post_andon_comment(client, andon)
    _release_stopped_issue(posted.andon)
    ns = andon_namespace(posted.andon)
    if ns != _ns():
        client.issue_update(
            posted.andon.issue,
            labels_add=[f"{ns}:andon-{posted.andon.kind}"],
        )
        for sink in sinks or []:
            sink.emit(posted.andon)
        path = metrics_path if metrics_path is not None else _default_metrics_path()
        _write_raise_metrics(path, posted)
        _start_on_raise(path, posted.andon)
        return

    phase = phase_for_step(posted.andon.step, get_config())
    running = "running"

    def change(st: IssueState) -> IssueState:
        st = _with_andon(posted.andon.kind)(st)
        if phase is not None and st.phases.get(phase) == running:
            st = replace(st, phases={k: v for k, v in st.phases.items() if k != phase})
        return st

    project_issue(client, posted.andon.issue, change)

    for sink in sinks or []:
        sink.emit(posted.andon)

    path = metrics_path if metrics_path is not None else _default_metrics_path()
    _write_raise_metrics(path, posted)
    _start_on_raise(path, posted.andon)


def _release_stopped_issue(andon: AndonRecord) -> None:
    """Best-effort: remove queue tracking for the stopped issue."""
    try:
        QueueStore().drop_stopped_issue(andon.issue, f"stopped: andon {andon.id}")
    except Exception:
        logger.warning(
            "failed to drop stopped issue #%s (%s); "
            "remove this issue from queue state manually",
            andon.issue,
            andon.id,
            exc_info=True,
        )


def list_open(client: Any) -> list[AndonRecord]:
    """Return all unanswered Andons from open Issues' comments."""
    return [e.andon for e in _iter_open_entries(client)]


def list_open_records(client: Any) -> list[dict[str, Any]]:
    """Return list_open() as dicts with enrichment fields and comment metadata."""
    records: list[dict[str, Any]] = []
    for issue in iter_open_andon_issues(client):
        trust = trusted_andon_comments(client, issue["number"])
        if trust.trust_blocked:
            continue
        comments = list(trust.comments)
        entries = _fold_open_entries(comments)
        state: str | None = None
        issue_edited_at: str | None = None
        from issuesmith.config import get_config

        if entries and get_config().andon.agent_answer.after_issue_edit:
            issue_edited_at = issue_body_edited_at(client, int(issue["number"]))
        if entries:
            try:
                state = design_state(int(issue["number"]), str(issue.get("body") or ""))
            except Exception:
                logger.warning(
                    "design state for issue #%s not computed; andon actions use the defaults",
                    issue["number"],
                    exc_info=True,
                )
        for e in entries:
            row = _enrich_andon_record(
                e.andon,
                comments,
                comment_index=e.comment_index,
                design_state=state,
                raised_at=e.raised_at,
                issue_edited_at=issue_edited_at,
            )
            row["raised_at"] = e.raised_at
            row["notes"] = dict(e.notes)
            records.append(row)
    return records


def note(client: Any, andon_id: str, key: str, value: str) -> None:
    """Post a note comment (``key=value``) on the Issue of the open andon ``andon_id``.

    Labels, metrics and resume are left untouched. Raises ValueError for an empty key
    and AndonNotFoundError (a KeyError) when no unanswered andon has that id.
    """
    if not key:
        raise ValueError("note key must not be empty")
    target = next((e.andon for e in _iter_open_entries(client) if e.andon.id == andon_id), None)
    if target is None:
        raise AndonNotFoundError(andon_id)
    client.issue_comment(target.issue, _note_comment(andon_id, key, value))


def _answered_action_on_named_issue(client: Any, andon_id: str) -> str | None:
    """Closing answer for ``andon_id`` found on the Issue its id names, if any."""
    named = _resume_target(andon_id, "resume")
    if named is None:
        return None
    try:
        trust = trusted_andon_comments(client, named[0])
    except Exception:
        return None
    if trust.trust_blocked:
        return None
    return _last_answer_action(list(trust.comments), andon_id)


def answer(
    client: Any,
    andon_id: str,
    action: str,
    *,
    metrics_path: Path | None = None,
    answered_by: str = "human",
    via: str = "",
    via_job: str = "",
) -> str | None:
    """Post answer comment, drop the andon kind from the projected labels, call resume hook."""
    _validate_answered_by(answered_by)
    _validate_via(via)
    _validate_via_job(via_job)

    target: AndonRecord | None = None
    answered_action: str | None = None
    blocked_issues: list[int] = []
    for issue in iter_open_andon_issues(client):
        trust = trusted_andon_comments(client, issue["number"])
        if trust.trust_blocked:
            blocked_issues.append(int(issue["number"]))
            continue
        comments = list(trust.comments)
        open_match = [e for e in _fold_open_entries(comments) if e.andon.id == andon_id]
        if open_match:
            target = open_match[-1].andon
            break
        last = _last_answer_action(comments, andon_id)
        if last is not None and answered_action is None:
            answered_action = last

    if target is None:
        if blocked_issues and answered_action is None:
            raise CommentTrustUnavailableError(
                f"comment authors of Issue #{blocked_issues[0]} could not be checked; "
                f"andon {andon_id} was not answered"
            )
        if answered_action is None:
            answered_action = _answered_action_on_named_issue(client, andon_id)
        if answered_action is not None:
            raise AndonNotFoundError(andon_id, answered_action=answered_action)
        raise AndonNotFoundError(andon_id)

    _check_answer_action(target, action)

    widen_plan: tuple[str, bool] | None = None
    resume_target = _resume_target(andon_id, action, target)
    if resume_target is not None:
        issue_num, from_step = resume_target
        _refuse_changed_design_answer(client, andon_id, action, issue_num, from_step)
        blockers = resume_blockers(issue_num, from_step)
        if action.startswith("widen:"):
            widen_plan = _widen_redirect(
                from_step, blockers, lambda s: resume_blockers(issue_num, s)
            )
            if widen_plan is None:
                raise ResumeBlockedError(
                    format_blockers_message(issue_num, from_step, blockers or [])
                )
        elif blockers:
            raise ResumeBlockedError(
                format_blockers_message(issue_num, from_step, blockers)
            )

    with _answer_lock(target.issue, andon_id, action):
        fresh_trust = trusted_andon_comments(client, target.issue)
        if fresh_trust.trust_blocked:
            raise CommentTrustUnavailableError(
                f"comment authors of Issue #{target.issue} could not be checked; "
                f"andon {andon_id} was not answered"
            )
        fresh = list(fresh_trust.comments)
        if not any(e.andon.id == andon_id for e in _fold_open_entries(fresh)):
            raise AndonNotFoundError(
                andon_id, answered_action=_last_answer_action(fresh, andon_id)
            )
        incident = _open_incident(fresh, andon_id)
        reply = _answer_comment(andon_id, action, answered_by)
        client.issue_comment(target.issue, reply)
        remaining = _open_kinds_after(fresh, andon_id, _ns())
        project_issue(
            client, target.issue, lambda st: replace(st, andon_kinds=remaining)
        )

        path = metrics_path if metrics_path is not None else _default_metrics_path()
        recorded_via = via if via else "unknown"
        extra: dict[str, Any] = {
            "action": action,
            "answered_by": answered_by,
            "via": recorded_via,
        }
        if incident:
            extra["incident"] = incident
        if via_job:
            extra["via_job"] = via_job
        _write_metrics(path, "andon_answered", target, extra)
    hook_result = _call_resume_hook(
        client, andon_id, action, target, widen_plan=widen_plan
    )
    if action == "reject":
        _close_rejected(client, target)
    return hook_result


def _last_answer_action(comments: list[dict], andon_id: str) -> str | None:
    """Action of the last answer comment for ``andon_id`` ('' when it has none recorded)."""
    found: str | None = None
    for comment in comments:
        parsed = _parse_answer_comment(str(comment.get("body") or ""))
        if parsed is not None and parsed[0] == andon_id:
            found = parsed[1] or ""
    return found


def _refuse_changed_design_answer(
    client: Any, andon_id: str, action: str, issue_num: int, from_step: str
) -> None:
    """Raise ResumeBlockedError when the resume this answer triggers would be refused for a changed design."""
    try:
        body = str(client.issue_get(issue_num, fields=["body"]).get("body") or "")
        state = changed_design_state(issue_num, body, from_step=from_step)
    except Exception as exc:
        logger.warning(
            "andon answer %s: design check skipped for issue #%s (%s); answering as before",
            andon_id,
            issue_num,
            exc,
        )
        return
    if state is None:
        return
    raise ResumeBlockedError(
        f"answer {andon_id} {action} refused: the design changed since the worktree was created ({state})",
        hint=(
            "answer design_changed to delete the worktree and its branch and resume from the "
            f"prepare step: python3 -m issuesmith andon answer {andon_id} design_changed"
        ),
    )


@contextlib.contextmanager
def _answer_lock(issue: int, andon_id: str, action: str) -> Iterator[None]:
    """Serialize answers to one Issue on this machine; continue unlocked when the lock cannot be used."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(QueueStore().andon_answer_lock(issue))
        except TimeoutError as exc:
            raise IssuesmithError(
                f"another answer to issue #{issue} is in progress",
                code="FAILED",
                hint=f"retry python3 -m issuesmith andon answer {andon_id} {action} in a few seconds",
            ) from exc
        except (ConfigError, OSError) as exc:
            logger.warning(
                "andon answer lock for issue #%s unavailable (%s); fix paths.queue_lock; answering without it",
                issue,
                exc,
            )
        yield


def answer_if_open(
    client: Any,
    andon_id: str,
    action: str,
    *,
    metrics_path: Path | None = None,
    namespace: str | None = None,
) -> None:
    """Post answer comment and remove label if the andon is open; silently skip if not found.

    Unlike answer(), does not call _call_resume_hook and does not raise KeyError
    when the andon is not found (e.g. already closed). Skips entirely when client is None.
    """
    if client is None:
        return

    cfg_ns = _ns()
    external_namespace = (
        namespace if namespace is not None and namespace != "" and namespace != cfg_ns else None
    )

    target: AndonRecord | None = None
    incident = ""
    comments: list[dict] = []
    if external_namespace is not None:
        target = _find_andon_in_namespace(client, andon_id, external_namespace)
        if target is not None:
            trust = trusted_andon_comments(client, target.issue)
            if trust.trust_blocked:
                return
            comments = list(trust.comments)
            incident = _open_incident(comments, andon_id)
    else:
        for issue in iter_open_andon_issues(client):
            trust = trusted_andon_comments(client, issue["number"])
            if trust.trust_blocked:
                continue
            comments = list(trust.comments)
            incident = _open_incident(comments, andon_id)
            for comment in comments:
                parsed = from_comment(str(comment.get("body") or ""))
                if parsed is not None and parsed.id == andon_id:
                    target = parsed
                    break
            if target is not None:
                break

    if target is None:
        logger.debug("answer_if_open: andon not found (already closed?): %s", andon_id)
        return

    reply = _answer_comment(andon_id, action, "observe")
    client.issue_comment(target.issue, reply)
    if external_namespace is not None:
        if target.kind not in _open_kinds_after(comments, andon_id, external_namespace):
            client.issue_update(
                target.issue,
                labels_remove=[f"{external_namespace}:andon-{target.kind}"],
            )
    else:
        remaining = _open_kinds_after(comments, andon_id, cfg_ns)
        project_issue(
            client, target.issue, lambda st: replace(st, andon_kinds=remaining)
        )

    path = metrics_path if metrics_path is not None else _default_metrics_path()
    answered_extra: dict[str, Any] = {
        "action": action,
        "answered_by": "observe",
        "via": "observe",
    }
    if incident:
        answered_extra["incident"] = incident
    _write_metrics(path, "andon_answered", target, answered_extra)

def _count_auto_answer_notes(client: Any, issue: int, rule_name: str) -> int | None:
    """Count auto-answer notes for the rule; ``None`` when comment authors cannot be checked."""
    trust = trusted_andon_comments(client, issue)
    if trust.trust_blocked:
        return None
    count = 0
    for comment in trust.comments:
        parsed = _parse_note(str(comment.get("body") or ""))
        if parsed is None:
            continue
        _, key, value = parsed
        if key == "auto_answer" and value == rule_name:
            count += 1
    return count


def _andon_matches_rule(andon: AndonRecord, rule: Any) -> bool:
    match = rule.match
    if not match:
        return False
    if "rule_id" in match:
        prefix = str(match["rule_id"])
        rid = andon.rule_id
        if rid != prefix and not rid.startswith(prefix + "."):
            return False
    if "step" in match and andon.step != str(match["step"]):
        return False
    if "kind" in match and andon.kind != str(match["kind"]):
        return False
    return True


WIDEN_REPAIR_CANDIDATES = "widen_repair_candidates"


def _widen_candidates_action(andon: AndonRecord, max_files: int) -> tuple[str | None, str]:
    """Build ``widen:<files>`` from ``facts.repair_widen_candidates`` or refuse the whole list."""
    raw = (andon.facts or {}).get("repair_widen_candidates")
    if not isinstance(raw, list):
        return None, "missing: repair_widen_candidates"
    entries = [str(e) for e in raw]
    if not entries:
        return None, "empty: repair_widen_candidates"
    if len(entries) > max_files:
        return None, f"too_many: {len(entries)} > {max_files}"
    checks: list[tuple[str, Any]] = [
        ("absolute", lambda e: e.startswith("/")),
        ("parent", lambda e: ".." in e.split("/")),
        ("comma", lambda e: "," in e),
        ("directory", lambda e: e.endswith("/")),
        ("wildcard", lambda e: any(c in e for c in "*?[")),
        ("document", lambda e: e.lower().endswith(".md")),
    ]
    for name, bad in checks:
        for entry in entries:
            if bad(entry):
                return None, f"{name}: {entry}"
    if andon.rule_id == "implement.no_commit":
        allowed = (andon.facts or {}).get("widen_allowed_paths")
        if not isinstance(allowed, list):
            return None, "missing: widen_allowed_paths"
        refusal = _implement_widen_refusal(entries, [str(a) for a in allowed])
        if refusal:
            return None, refusal
    return "widen:" + ",".join(entries), ""


def _implement_widen_refusal(entries: list[str], allowed: list[str]) -> str:
    """Return ``""`` when every entry may be widened for an ``implement.no_commit`` andon (whatever the step is called).

    A test file is a path with a directory part named ``tests`` or ``test``, or
    whose file name matches ``test_*.py``, ``*_test.py`` or ``conftest.py``.
    A file is in the same package as an allowed path when its parent directory
    equals the parent directory of an allowed entry (for an entry ending in
    ``/``, the entry itself without the slash; glob characters in the file-name
    part of an entry are allowed, the directory part is compared as written).
    Otherwise the result is ``outside_package: <first refused entry>``.
    """
    import fnmatch
    import posixpath

    allowed_dirs = set()
    for a in allowed:
        a = a.strip()
        if a.endswith("/"):
            allowed_dirs.add(a.rstrip("/"))
        else:
            allowed_dirs.add(posixpath.dirname(a))
    for entry in entries:
        parts = entry.split("/")
        name = parts[-1]
        is_test = (
            any(p in ("tests", "test") for p in parts[:-1])
            or fnmatch.fnmatchcase(name, "test_*.py")
            or fnmatch.fnmatchcase(name, "*_test.py")
            or name == "conftest.py"
        )
        if is_test or posixpath.dirname(entry) in allowed_dirs:
            continue
        return f"outside_package: {entry}"
    return ""


def plan_auto_answers(
    client: Any,
    rules: tuple[Any, ...],
    *,
    active_issues: Collection[int] = (),
) -> AutoAnswerPlan:
    """Plan automatic andon answers from declarative rules."""
    active = set(active_issues)
    plan = AutoAnswerPlan()
    for andon in list_open(client):
        if andon.issue in active:
            continue
        matched_rule = None
        for rule in rules:
            if _andon_matches_rule(andon, rule):
                matched_rule = rule
                break
        if matched_rule is None:
            if andon.kind == "decision":
                plan.escalations.append(
                    {
                        "kind": "decision",
                        "issue": andon.issue,
                        "andon_id": andon.id,
                        "summary": andon.summary,
                    }
                )
            continue
        used = _count_auto_answer_notes(client, andon.issue, matched_rule.name)
        if used is None:
            continue
        if used >= matched_rule.max_per_issue:
            plan.escalations.append(
                {
                    "kind": "auto_answer_exhausted",
                    "issue": andon.issue,
                    "andon_id": andon.id,
                    "rule": matched_rule.name,
                    "summary": andon.summary,
                }
            )
            continue
        action = matched_rule.action
        if _has_model_unavailable(andon) and (
            action == "resume" or str(action).startswith("resume_from_")
        ):
            plan.escalations.append(
                {
                    "kind": "auto_answer_refused",
                    "issue": andon.issue,
                    "andon_id": andon.id,
                    "rule": matched_rule.name,
                    "reason": "model_unavailable",
                    "summary": andon.summary,
                }
            )
            continue
        if action == WIDEN_REPAIR_CANDIDATES:
            concrete, reason = _widen_candidates_action(
                andon, int(getattr(matched_rule, "max_files", 5))
            )
            if concrete is None:
                plan.escalations.append(
                    {
                        "kind": "auto_answer_refused",
                        "issue": andon.issue,
                        "andon_id": andon.id,
                        "rule": matched_rule.name,
                        "reason": reason,
                        "summary": andon.summary,
                    }
                )
                continue
            action = concrete
        plan.answers.append(
            {
                "andon_id": andon.id,
                "issue": andon.issue,
                "rule": matched_rule.name,
                "action": action,
            }
        )
    return plan


def apply_auto_answers(client: Any, plan: AutoAnswerPlan) -> AutoAnswerPlan:
    """Apply a plan: note first, then answer (so counts advance even if answer fails).

    Entries whose answer was refused or whose resume failed are removed from
    ``plan.answers``; a failed resume is also recorded as a ``resume_failed``
    escalation, logged and commented on the Issue.
    """
    applied: list[dict[str, Any]] = []
    for entry in list(plan.answers):
        andon_id = str(entry["andon_id"])
        action = str(entry["action"])
        rule_name = str(entry["rule"])
        issue = int(entry["issue"])
        if trusted_andon_comments(client, issue).trust_blocked:
            logger.warning(
                "auto_answer: comment authors of issue #%s cannot be checked; "
                "andon %s not answered this pass",
                issue,
                andon_id,
            )
            continue
        client.issue_comment(issue, _note_comment(andon_id, "auto_answer", rule_name))
        try:
            reason = answer(
                client,
                andon_id,
                action,
                answered_by=f"rule:{rule_name}",
                via="auto_answer",
            )
            if isinstance(reason, str) and reason:
                logger.error(
                    "auto_answer: resume after answer %s (rule %s) failed on issue #%s: %s",
                    andon_id,
                    rule_name,
                    issue,
                    reason,
                )
                plan.escalations.append(
                    {
                        "kind": "resume_failed",
                        "issue": issue,
                        "andon_id": andon_id,
                        "rule": rule_name,
                        "summary": reason,
                    }
                )
                try:
                    client.issue_comment(
                        issue,
                        f"auto_answer `{rule_name}`: andon `{andon_id}` was answered "
                        f"`{action}`, but the resume failed: {reason}",
                    )
                except Exception as exc:
                    logger.warning(
                        "auto_answer: could not post resume failure comment on issue #%s: %s",
                        issue,
                        exc,
                    )
                continue
            applied.append(entry)
        except CommentTrustUnavailableError as exc:
            logger.warning("auto_answer: andon %s not answered: %s", andon_id, exc)
        except AndonNotFoundError as exc:
            logger.info("auto_answer: andon %s not answered: %s", andon_id, exc)
        except ResumeBlockedError as exc:
            logger.warning(
                "auto_answer: resume blocked for andon %s action %s: %s",
                andon_id,
                action,
                exc,
            )
            plan.escalations.append(
                {
                    "kind": "resume_blocked",
                    "issue": issue,
                    "andon_id": andon_id,
                    "rule": rule_name,
                    "summary": str(exc),
                }
            )
    plan.answers = applied
    return plan


def write_closed_andons(
    client: Any,
    issue: int,
    *,
    after: str = "",
    metrics_path: Path | None = None,
) -> str:
    """Write andon_closed rows for unanswered andons on an Issue that lost andon labels."""
    data = client.issue_get(issue, fields=["state", "state_reason"])
    raw_state = str(data.get("state") or "") if isinstance(data, dict) else ""
    state = raw_state.lower()
    state_reason = data.get("state_reason") if isinstance(data, dict) else None
    trust = trusted_andon_comments(client, issue)
    if trust.trust_blocked:
        return after
    comments = list(trust.comments)
    by_id: dict[str, _OpenEntry] = {}
    for entry in _fold_open_entries(comments):
        by_id[entry.andon.id] = entry
    path = metrics_path if metrics_path is not None else _default_metrics_path()
    newest = after
    for entry in by_id.values():
        raised_at = entry.raised_at
        if not raised_at:
            continue
        if after and raised_at <= after:
            continue
        closed: dict[str, Any] = {
            "reason": "issue_closed" if state == "closed" else "label_removed",
        }
        if entry.andon.incident:
            closed["incident"] = entry.andon.incident
        if state == "closed" and state_reason:
            closed["state_reason"] = state_reason
        _write_metrics(path, "andon_closed", entry.andon, closed)
        if raised_at > newest:
            newest = raised_at
    return newest


__all__ = [
    "AndonRecord",
    "AndonSink",
    "ResumeBlockedError",
    "answer",
    "answer_ends_run",
    "answer_from_comment",
    "answer_if_open",
    "apply_auto_answers",
    "diagnosis_signature",
    "from_comment",
    "iter_open_andon_issues",
    "list_open",
    "list_open_records",
    "note",
    "open_andon_kinds",
    "plan_auto_answers",
    "premise_confirmed",
    "raise_andon",
    "raise_step_andon",
    "redesign_options",
    "trusted_andon_comments",
    "widen_resume_step",
    "write_closed_andons",
]
