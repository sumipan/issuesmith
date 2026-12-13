"""Tests for StepResult 3-value contract (Issue #3505).

Covers: construction, compat layer (old exit_code/pipeline_status → new),
construction-time marker acceptance with all three status values (the R3
preflight-parity check was removed in #3628), and irreversible flag.
"""
from __future__ import annotations

import pytest

from issuesmith.contract import Andon, StepResult, StepVerdict
from issuesmith.engine import RetryReason, RetrySignal

# ---------------------------------------------------------------------------
# New API construction
# ---------------------------------------------------------------------------


class TestStepResultFactoryMethods:
    """Refs #9806 AC1 — canonical constructors for done and andon results."""

    def test_done_factory_sets_status_and_markers(self):
        r = StepResult.done(markers=["X"])
        assert r.status == "done"
        assert r.markers == ["X"]

    def test_from_andon_factory_sets_status_and_andon(self):
        a = Andon(kind="blocked", rule_id="step.test")
        r = StepResult.from_andon(a)
        assert r.status == "andon"
        assert r.andon is a


class TestStepResultShapeValidation:
    """Refs #9806 AC2 — invalid field combinations raise at construction."""

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"status": "done", "andon": Andon(kind="decision")},
            {"status": "done", "retry": RetrySignal(reason=RetryReason.QUOTA_PAUSED)},
            {"status": "andon", "andon": None},
            {"status": "retry", "retry": None},
            {"status": "andon", "markers": ["X_DONE"], "andon": Andon(kind="decision")},
            {"status": "failed"},
        ],
    )
    def test_invalid_shape_raises_value_error(self, kwargs):
        with pytest.raises(ValueError):
            StepResult(**kwargs)


class TestStepResultDoneStatus:
    def test_done_with_markers(self):
        r = StepResult(status="done", markers=["M1_DONE"])
        assert r.status == "done"
        assert r.markers == ["M1_DONE"]

    def test_done_default_empty_markers(self):
        r = StepResult(status="done")
        assert r.markers == []
        assert r.status == "done"

    def test_done_multiple_markers(self):
        r = StepResult(status="done", markers=["M1_DONE", "SUB_CREATED"])
        assert len(r.markers) == 2

    def test_done_with_artifacts(self):
        r = StepResult(status="done", markers=["M1_DONE"], artifacts={"key": "val"})
        assert r.artifacts == {"key": "val"}

    def test_done_irreversible(self):
        r = StepResult(status="done", markers=["MERGE_DONE"], irreversible=True)
        assert r.irreversible is True


class TestStepResultRetryStatus:
    def test_retry_with_signal(self):
        sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None)
        r = StepResult(status="retry", retry=sig)
        assert r.status == "retry"
        assert r.retry is sig

    def test_retry_no_markers_needed(self):
        sig = RetrySignal(reason=RetryReason.RATE_LIMITED, after=None)
        r = StepResult(status="retry", retry=sig)
        assert r.markers == []


class TestStepResultAndonStatus:
    def test_andon_kind_broken(self):
        r = StepResult(status="andon", andon=Andon(kind="broken"))
        assert r.status == "andon"
        assert r.andon is not None
        assert r.andon.kind == "broken"

    def test_andon_kind_blocked(self):
        r = StepResult(status="andon", andon=Andon(kind="blocked"))
        assert r.andon.kind == "blocked"

    def test_andon_with_summary(self):
        r = StepResult(status="andon", andon=Andon(kind="broken", summary="gate failed"))
        assert r.andon.summary == "gate failed"


# ---------------------------------------------------------------------------
# Compat layer: old exit_code/pipeline_status → new markers
# ---------------------------------------------------------------------------


class TestStepResultCompatLayer:
    def test_old_exit0_pipeline_status_converts_to_markers(self):
        r = StepResult(exit_code=0, pipeline_status="M1_DONE")
        assert "M1_DONE" in r.markers
        assert r.status == "done"

    def test_old_exit0_pipeline_status_worktree_ready(self):
        r = StepResult(exit_code=0, pipeline_status="WORKTREE_READY")
        assert "WORKTREE_READY" in r.markers

    def test_old_exit1_pipeline_status_not_in_markers(self):
        # exit_code=1 failures are not converted to markers
        r = StepResult(exit_code=1, pipeline_status="MERGE_FAILED")
        assert r.exit_code == 1
        assert r.pipeline_status == "MERGE_FAILED"

    def test_old_recovery_preserved(self):
        r = StepResult(exit_code=1, pipeline_status="MERGE_FAILED", recovery="retry later")
        assert r.recovery == "retry later"

    def test_old_exit0_empty_status_no_markers(self):
        r = StepResult(exit_code=0, pipeline_status="")
        assert r.markers == []

    def test_old_exit0_appends_pipeline_status_when_markers_present(self):
        r = StepResult(exit_code=0, pipeline_status="A_DONE", markers=["B_DONE"])
        assert r.markers == ["B_DONE", "A_DONE"]


# ---------------------------------------------------------------------------
# Construction-time marker acceptance (preflight parity removed in #3628)
# ---------------------------------------------------------------------------


class TestMarkerAcceptanceWithNewStatus:
    """StepResult no longer runs a preflight-parity check in __post_init__;
    any marker is accepted for all three status values."""

    def test_done_status_non_stop_marker_passes(self):
        # "WORKTREE_READY" is not a stop status → no error
        r = StepResult(status="done", markers=["WORKTREE_READY"])
        assert r.status == "done"

    def test_retry_status_no_markers_passes(self):
        sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED, after=None)
        r = StepResult(status="retry", retry=sig)
        assert r.status == "retry"

    def test_andon_status_no_markers_passes(self):
        r = StepResult(status="andon", andon=Andon(kind="broken"))
        assert r.status == "andon"

    def test_known_stop_marker_passes(self):
        # MERGE_FAILED is a known stop marker
        r = StepResult(status="done", markers=["MERGE_FAILED"])
        assert "MERGE_FAILED" in r.markers

    def test_unknown_stop_marker_is_accepted(self):
        # Regression for #3628: unknown stop markers must not raise anymore
        r = StepResult(status="done", markers=["UNKNOWN_FAILED"])
        assert "UNKNOWN_FAILED" in r.markers
        c = StepResult(exit_code=1, pipeline_status="UNKNOWN_FAILED")
        assert c.pipeline_status == "UNKNOWN_FAILED"

    def test_compat_known_stop_pipeline_status_passes(self):
        r = StepResult(exit_code=1, pipeline_status="MERGE_FAILED")
        assert r.pipeline_status == "MERGE_FAILED"


# ---------------------------------------------------------------------------
# Andon dataclass
# ---------------------------------------------------------------------------


class TestAndonSpec:
    def test_andon_only_kind(self):
        a = Andon(kind="broken")
        assert a.kind == "broken"
        assert a.summary == ""

    def test_andon_with_summary(self):
        a = Andon(kind="decision", summary="choose migration path")
        assert a.summary == "choose migration path"

    def test_andon_kinds(self):
        for kind in ("decision", "blocked", "broken"):
            a = Andon(kind=kind)
            assert a.kind == kind


# ---------------------------------------------------------------------------
# StepVerdict dataclass
# ---------------------------------------------------------------------------


class TestStepVerdict:
    def test_passed(self):
        v = StepVerdict(passed=True)
        assert v.passed is True
        assert v.reason == ""

    def test_failed_with_reason(self):
        v = StepVerdict(passed=False, reason="wrong milestone")
        assert v.passed is False
        assert v.reason == "wrong milestone"
