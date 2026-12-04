"""Tests for _context_to_step execution_constraints extraction (#3445).

Also covers step contract canonical location in issuesmith.contract (#4272).
"""

from __future__ import annotations

import dataclasses

import pytest

from issuesmith.contract import Andon, StepContext, StepResult, StepVerdict

_REMOVED_STAGE_RESULT_FIELDS = (
    "m1_result_filename",
    "m1r_result_filename",
    "p1_result_filename",
    "p2_result_filename",
    "p3_result_filename",
)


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


def test_step_context_has_no_stage_result_filename_fields() -> None:
    """Refs sumipan/nexus#8494 — StepContext drops stage-named result path fields."""
    names = {f.name for f in dataclasses.fields(StepContext)}
    for field in _REMOVED_STAGE_RESULT_FIELDS:
        assert field not in names


@pytest.mark.parametrize("field_name", _REMOVED_STAGE_RESULT_FIELDS)
def test_step_context_rejects_removed_stage_result_filename_fields(
    field_name: str,
) -> None:
    """Refs sumipan/nexus#8494 — removed fields are not accepted as kwargs."""
    base = dict(
        issue_number="1",
        base_branch="main",
        handler_name="impl",
        is_cross_repo="false",
        target_clone_path="/tmp/clone",
        source="order",
        workflow_name="issuesmith",
    )
    with pytest.raises(TypeError):
        StepContext(**base, **{field_name: "x.md"})


def test_context_to_step_does_not_require_stage_result_filename_fields() -> None:
    """Refs sumipan/nexus#8494 — dispatch mapping ignores removed context keys."""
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
        }
    )
    for field in _REMOVED_STAGE_RESULT_FIELDS:
        assert not hasattr(ctx, field)
