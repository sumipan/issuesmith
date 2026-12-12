"""Run the design LLM step for the reference develop line."""

from __future__ import annotations

from issuesmith.config import StepConfig, get_config
from issuesmith.contract import Andon, StepContext, StepResult
from issuesmith.forge import get_forge
from issuesmith.verbs import determine_tier, run_verified

DESIGN_DONE = "DESIGN_DONE"
DESIGN_FAILED = "DESIGN_FAILED"

_BROKEN_SUMMARY = (
    "design step needs template, verify: design_doc and an id in steps"
)


def _resolve_step_id(step: StepConfig) -> str | None:
    for step_id, configured in get_config().steps.items():
        if configured is step:
            return step_id
    return None


def _broken() -> StepResult:
    return StepResult(
        status="andon",
        andon=Andon(
            kind="broken",
            rule_id="design.config_invalid",
            summary=_BROKEN_SUMMARY,
        ),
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
    variables = [
        f"issue_number={ctx.issue_number}",
        f"execution_constraints={ctx.execution_constraints}",
    ]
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
    )
    if rc == 0:
        return StepResult(status="done")
    return StepResult(
        status="andon",
        andon=Andon(
            kind="blocked",
            rule_id="design.verify_failed",
            summary=(
                f"design: order failed or verify still failing after {max_loops} "
                f"recovery attempts (exit {rc})"
            ),
        ),
    )
