"""Run the design LLM step for the reference develop line."""

from __future__ import annotations

from issuesmith.andon import premise_confirmed, trusted_andon_comments
from issuesmith.config import StepConfig, get_config
from issuesmith.contract import Andon, StepContext, StepResult
from issuesmith.engine import VerifiedFailure
from issuesmith.forge import get_forge
from issuesmith.lines.develop._shared import resolve_step_id as _resolve_step_id
from issuesmith.step_tier import determine_tier
from issuesmith.verbs import run_verified

DESIGN_DONE = "DESIGN_DONE"
DESIGN_FAILED = "DESIGN_FAILED"
DESIGN_NOT_NEEDED = "DESIGN_NOT_NEEDED"

_BROKEN_SUMMARY = (
    "design step needs template, verify: design_doc and an id in steps"
)

_SUMMARY_MAX_LEN = 1000


def _broken() -> StepResult:
    return StepResult(
        status="andon",
        andon=Andon(
            kind="broken",
            rule_id="design.misconfigured",
            summary=_BROKEN_SUMMARY,
        ),
    )


def _truncate_summary(text: str) -> str:
    stripped = text.strip()
    if len(stripped) <= _SUMMARY_MAX_LEN:
        return stripped
    return stripped[:_SUMMARY_MAX_LEN]


def _andon_for_verified_failure(
    failure: VerifiedFailure, step_id: str,
) -> Andon:
    language = get_config().language
    resume = f"resume_from_{step_id}"
    if failure.kind == "reply_invalid":
        return Andon(
            kind="blocked",
            rule_id="design.reply_invalid",
            summary=language.message(
                "design.reply_invalid", detail=_truncate_summary(failure.detail)
            ),
            options=[resume],
        )
    if failure.kind == "declined" and failure.code == DESIGN_NOT_NEEDED:
        reason = _truncate_summary(failure.detail)
        if reason:
            summary = language.message("design.not_needed", reason=reason)
        else:
            summary = language.message("design.not_needed_no_reason")
        return Andon(
            kind="decision",
            rule_id="design.not_needed",
            summary=summary,
            options=["reject", "premise_confirmed", resume],
        )
    if failure.kind == "declined":
        reason = _truncate_summary(failure.detail)
        if reason:
            summary = language.message("design.declined", reason=reason)
        else:
            summary = language.message("design.declined_no_reason")
        return Andon(
            kind="decision",
            rule_id="design.declined",
            summary=summary,
            options=[resume, "reject"],
        )
    if failure.kind == "verify_failed":
        report = _truncate_summary(failure.detail)
        return Andon(
            kind="blocked",
            rule_id="design.verify_failed",
            summary=language.message("design.verify_failed", report=report),
            options=[resume],
        )
    detail = _truncate_summary(failure.detail)
    if not detail:
        detail = "no output"
    return Andon(
        kind="blocked",
        rule_id="engine.process_failed",
        summary=language.message("design.process_failed", detail=detail),
        options=[resume],
    )


def run(
    ctx: StepContext,
    step: StepConfig,
    *,
    verifier=run_verified,
) -> StepResult:
    """Run design order under verify/recover contract for the develop reference line."""
    if not step.template or step.verify != "design_doc":
        return _broken()
    step_id = _resolve_step_id(step)
    if step_id is None:
        return _broken()

    cfg = get_config()
    template_path = str(cfg.paths.template_dir / step.template)
    if step.tier is None:
        tier = "heavy"
    else:
        issue = int(ctx.issue_number)
        body = str(get_forge().issue_get(issue, fields=["body"]).get("body") or "")
        tier = determine_tier(step_id, body=body)

    if step.recover_template:
        recover_template = str(cfg.paths.template_dir / step.recover_template)
        max_loops = 2
    else:
        recover_template = ""
        max_loops = 0

    verify_cmd = f"python3 -m issuesmith verify {step_id} {ctx.issue_number}"
    trust = trusted_andon_comments(get_forge(), int(ctx.issue_number))
    if not trust.trust_blocked and premise_confirmed(
        list(trust.comments), int(ctx.issue_number), step_id
    ):
        premise_note = get_config().language.message("design.premise_confirmed")
    else:
        premise_note = ""
    variables = [
        f"issue_number={ctx.issue_number}",
        f"execution_constraints={ctx.execution_constraints}",
        f"premise_note={premise_note}",
    ]
    captured_failure: list[VerifiedFailure] = []

    def _on_failure(failure: VerifiedFailure) -> None:
        captured_failure.append(failure)

    rc = verifier(
        "design",
        template_path,
        variables,
        [],
        DESIGN_FAILED,
        verify_cmd,
        recover_template,
        max_loops=max_loops,
        cwd=str(cfg.root),
        tier=tier,
        emit_status=DESIGN_DONE,
        on_failure=_on_failure,
    )
    if rc == 0:
        return StepResult(status="done")
    if not captured_failure:
        return StepResult(
            status="andon",
            andon=Andon(
                kind="blocked",
                rule_id="engine.process_failed",
                summary=get_config().language.message(
                    "design.process_failed", detail="no output"
                ),
                options=[f"resume_from_{step_id}"],
            ),
        )
    return StepResult(
        status="andon",
        andon=_andon_for_verified_failure(captured_failure[0], step_id),
    )
