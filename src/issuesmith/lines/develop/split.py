"""Create child Issues from a milestone split plan (reference develop line)."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from string import Template
from typing import Any, Callable

from issuesmith.config import StepConfig, get_config
from issuesmith.contract import Andon, StepContext, StepResult
from issuesmith.engine import OrderRun
from issuesmith.forge import get_forge
from issuesmith.verbs import children as child_verbs

_ALLOWED_TEMPLATE_VARS = frozenset(
    {
        "issue_number",
        "row_number",
        "row_title",
        "child_body_file",
        "execution_constraints",
    }
)


def _resolve_step_id(step: StepConfig) -> str | None:
    for step_id, configured in get_config().steps.items():
        if configured is step:
            return step_id
    return None


def _label_names(issue: dict[str, Any]) -> set[str]:
    labels = issue.get("labels") or []
    names: set[str] = set()
    for item in labels:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.add(item["name"])
        elif isinstance(item, str):
            names.add(item)
    return names


def _misconfigured(summary: str) -> StepResult:
    return StepResult(
        status="andon",
        andon=Andon(kind="broken", rule_id="split.misconfigured", summary=summary),
    )


def _resume_option(step_id: str) -> list[str]:
    return [f"resume_from_{step_id}", "reject"]


def _blocked_resume(step_id: str, rule_id: str, summary: str) -> StepResult:
    return StepResult(
        status="andon",
        andon=Andon(
            kind="blocked",
            rule_id=rule_id,
            summary=summary,
            options=[f"resume_from_{step_id}"],
        ),
    )


def _decision_resume(step_id: str, rule_id: str, summary: str) -> StepResult:
    return StepResult(
        status="andon",
        andon=Andon(
            kind="decision",
            rule_id=rule_id,
            summary=summary,
            options=_resume_option(step_id),
        ),
    )


def _polish_body(
    *,
    ctx: StepContext,
    template_path: Path,
    template_name: str,
    entry: child_verbs.ChildPlanEntry,
    draft_body: str,
    order_runner: Callable[..., OrderRun],
) -> str:
    template = Template(template_path.read_text(encoding="utf-8"))
    needed = set(template.get_identifiers())
    extra = needed - _ALLOWED_TEMPLATE_VARS
    if extra:
        raise ValueError(
            "split template uses undefined variables: " + ", ".join(sorted(extra))
        )

    fd, body_path = tempfile.mkstemp(prefix="issuesmith-child-", suffix=".md")
    os.close(fd)
    body_file = Path(body_path)
    try:
        body_file.write_text(draft_body, encoding="utf-8")
        variables = {
            "issue_number": ctx.issue_number,
            "row_number": str(entry.row_number),
            "row_title": entry.title,
            "child_body_file": str(body_file),
            "execution_constraints": ctx.execution_constraints,
        }
        order = template.substitute(variables)
        run_result = order_runner(
            "implementation",
            order,
            cwd=str(ctx.worktree_path or Path.cwd()),
            template=template_name,
        )
        if run_result.returncode != 0 or run_result.reported:
            print(
                f"WARN: split body polish for row {entry.row_number} "
                f"returned {run_result.returncode} reported={run_result.reported!r}",
                file=sys.stderr,
            )
            return draft_body
        polished = body_file.read_text(encoding="utf-8")
        if not polished.strip():
            print(
                f"WARN: split body polish for row {entry.row_number} produced empty body",
                file=sys.stderr,
            )
            return draft_body
        return polished
    finally:
        body_file.unlink(missing_ok=True)


def run(
    ctx: StepContext,
    step: StepConfig,
    *,
    order_runner: Callable[..., OrderRun] = child_verbs.run_order,
) -> StepResult:
    """Parse the parent split plan, optionally polish drafts, and create child Issues."""
    step_id = _resolve_step_id(step)
    if step_id is None:
        return _misconfigured("split step is missing from issuesmith.yaml steps")

    cfg = get_config()
    language = cfg.language
    client = get_forge()
    parent_number = int(ctx.issue_number)
    parent = client.issue_get(
        parent_number,
        fields=["number", "body", "labels", "milestone", "title"],
    )
    labels = _label_names(parent)
    if not cfg.is_milestone(labels):
        return _decision_resume(
            step_id,
            "split.not_milestone",
            language.message("split.not_milestone"),
        )

    template_name = step.template
    template_path: Path | None = None
    if template_name:
        template_path = cfg.paths.template_dir / template_name
        if not template_path.is_file():
            return _misconfigured(language.message("split.misconfigured", detail=template_name))

    try:
        plan = child_verbs.plan_children(client, parent_number, repo=ctx.target_repo or cfg.repo)
    except child_verbs.ChildPlanError as exc:
        summary = language.message(
            "split.plan_invalid",
            violations="\n".join(f"- {v}" for v in exc.violations),
        )
        return _blocked_resume(step_id, "split.plan_invalid", summary)

    failed_rows: set[int] = set()
    failure_lines: list[str] = []
    created_lines: list[str] = []
    new_children: list[dict[str, Any]] = []
    for entry in plan.entries:
        blocked_deps = [
            dep for dep in entry.depends_on_rows if dep in failed_rows
        ]
        if blocked_deps:
            failed_rows.add(entry.row_number)
            failure_lines.append(
                language.message(
                    "split.row_skipped",
                    row=entry.row_number,
                    title=entry.title,
                    reason=f"depends on failed row(s): {', '.join(str(d) for d in blocked_deps)}",
                )
            )
            continue

        body: str | None = None
        if (
            entry.existing is None
            and template_path is not None
            and template_name is not None
        ):
            try:
                body = _polish_body(
                    ctx=ctx,
                    template_path=template_path,
                    template_name=template_name,
                    entry=entry,
                    draft_body=entry.draft_body,
                    order_runner=order_runner,
                )
            except ValueError as exc:
                return _misconfigured(language.message("split.misconfigured", detail=str(exc)))

        was_existing = entry.existing is not None
        try:
            child_number = child_verbs.create_child(
                client,
                parent_number,
                entry,
                body=body,
            )
        except child_verbs.ChildPlanError as exc:
            failed_rows.add(entry.row_number)
            detail = "; ".join(exc.violations)
            failure_lines.append(
                language.message(
                    "split.row_skipped",
                    row=entry.row_number,
                    title=entry.title,
                    reason=detail,
                )
            )
            continue

        row_outcomes[entry.row_number] = child_number
        if was_existing:
            created_lines.append(
                language.message(
                    "split.child_reused",
                    row=entry.row_number,
                    issue=child_number,
                    title=entry.title,
                )
            )
        else:
            created_lines.append(
                language.message(
                    "split.child_created",
                    row=entry.row_number,
                    issue=child_number,
                    title=entry.title,
                )
            )
            child_issue = client.issue_get(
                child_number,
                fields=["number", "title", "body", "labels", "milestone"],
            )
            new_children.append(child_issue)

    if failure_lines:
        summary = language.message(
            "split.children_failed",
            failures="\n".join(failure_lines),
            created="\n".join(created_lines) if created_lines else "- (none)",
        )
        return _decision_resume(step_id, "split.children_failed", summary)

    if new_children:
        validation = child_verbs.validate_children(client, parent_number, new_children)
        if validation:
            summary = language.message(
                "split.validation_failed",
                violations="\n".join(f"- {v}" for v in validation),
            )
            return _blocked_resume(step_id, "split.validation_failed", summary)

    try:
        client.issue_comment(
            parent_number,
            language.message(
                "split.done",
                created="\n".join(created_lines) if created_lines else "- (none)",
            ),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: split completion comment failed: {exc}", file=sys.stderr)

    return StepResult(status="done")
