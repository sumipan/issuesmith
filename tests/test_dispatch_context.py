"""Tests for _context_to_step execution_constraints extraction (#3445).

Also covers step contract canonical location in issuesmith.contract (#4272).
"""

from __future__ import annotations

from issuesmith.contract import Andon, StepContext, StepResult, StepVerdict


def test_contract_exports_step_types() -> None:
    """AC: StepContext / StepResult / Andon / StepVerdict importable from contract."""
    assert StepContext is not None
    assert StepResult is not None
    assert Andon is not None
    assert StepVerdict is not None


def test_step_result_compat_from_contract() -> None:
    """AC: contract StepResult preserves old exit_code/pipeline_status compat."""
    r = StepResult(exit_code=0, pipeline_status="M1_DONE")
    assert "M1_DONE" in r.markers
    assert r.status == "done"


def test_step_context_defaults_legacy_result_filenames() -> None:
    """Refs #8492: legacy result filename fields default to empty when omitted."""
    ctx = StepContext(
        issue_number="1",
        base_branch="main",
        handler_name="impl",
        is_cross_repo="false",
        target_clone_path="/tmp/clone",
        source="order",
        workflow_name="issuesmith",
    )
    assert ctx.m1_result_filename == ""
    assert ctx.m1r_result_filename == ""


def test_context_to_step_preserves_explicit_legacy_result_filenames() -> None:
    """Refs #8492: dispatch mapping keeps explicit legacy result filename values."""
    from issuesmith.ops.dispatch import _context_to_step

    ctx = _context_to_step(
        {
            "issue_number": "1",
            "base_branch": "main",
            "handler_name": "impl",
            "is_cross_repo": "false",
            "target_clone_path": "/tmp/clone",
            "source": "order",
            "workflow_name": "issuesmith",
            "m1_result_filename": "m1.md",
            "m1r_result_filename": "m1r.md",
        }
    )
    assert ctx.m1_result_filename == "m1.md"
    assert ctx.m1r_result_filename == "m1r.md"


