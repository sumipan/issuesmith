"""Tests for gates.review.ReviewGate (#4986)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.config import ReviewConfig, TierConfig, get_config
from issuesmith.contract import RetryReason, RetrySignal
from issuesmith.engine import (
    _ENGINE_TRANSIENT_PAUSE_SEC,
    _GUARDED_TRANSIENT_MAX,
    RoleSelection,
    _EngineProcess,
)
from issuesmith.gate_rules.ac_complete_rules import get_unchecked_count
from issuesmith.gates import GateBuildContext, GateBuildError, is_non_repairable_rule_id
from issuesmith.gates.review import (
    ReviewGate,
    _check_acceptance_criteria,
    _worktree_diff_lines,
    build_review_gate,
)
from issuesmith.pr_scope import DIFF_LINES_FALLBACK
from issuesmith.repair import evaluate_requires


def _review_cfg() -> ReviewConfig:
    return ReviewConfig(
        role="review",
        template="cp2.md",
        success_status="CP2_PASS",
        failure_status="CP2_FAIL",
    )


@pytest.fixture
def mock_review_forge() -> MagicMock:
    """Stub forge for review PASS paths that persist results on the Issue."""
    forge = MagicMock()
    ac = get_config().sections["acceptance_criteria"]
    forge.issue_get.return_value = {"body": f"## {ac}\n\n- [x] done\n"}
    with patch("issuesmith.gates.review.get_forge", return_value=forge):
        yield forge


def test_check_pass_returns_empty(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    gate = ReviewGate(_review_cfg(), "x", tmp_path, {"issue_number": "1"})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "ok\nPIPELINE_STATUS: CP2_PASS\n"),
    ):
        assert gate.check("", []) == []


def test_check_acceptance_criteria_leaves_get_unchecked_count_zero() -> None:
    """Refs #10450 — AC checkboxes are toggled only inside the AC section."""
    ac = get_config().sections["acceptance_criteria"]
    body = (
        f"## {ac}\n\n"
        "  - [ ] x\n"
        "- [ ] y\n\n"
        "## Other\n\n"
        "- [ ] z\n"
    )
    updated = _check_acceptance_criteria(body)
    assert get_unchecked_count(updated) == 0
    assert "- [ ] z" in updated


def test_pass_checks_only_acceptance_criteria_section(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    """Refs #10450 — PASS checks AC boxes only inside the AC section."""
    ac = get_config().sections["acceptance_criteria"]
    forge_body = (
        f"## {ac}\n\n"
        "- [ ] a\n"
        "- [ ] b\n\n"
        "## Other\n\n"
        "- [ ] c\n"
    )
    mock_review_forge.issue_get.return_value = {"body": forge_body}
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "7"})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ):
        assert gate.check("", []) == []
    mock_review_forge.issue_update.assert_called_once()
    update_call = mock_review_forge.issue_update.call_args
    assert update_call.args[0] == 7
    updated = update_call.kwargs["body"]
    assert "- [x] a" in updated
    assert "- [x] b" in updated
    assert "- [ ] c" in updated


def test_pass_skips_body_update_when_all_checked(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    """Refs #10450 — PASS skips issue_update when AC is already checked."""
    ac = get_config().sections["acceptance_criteria"]
    mock_review_forge.issue_get.return_value = {
        "body": f"## {ac}\n\n- [x] a\n",
    }
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "7"})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ):
        assert gate.check("", []) == []
    mock_review_forge.issue_update.assert_not_called()


def test_pass_posts_one_result_comment(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    """Refs #10450 — first PASS posts the review.passed comment."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "7"})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ):
        assert gate.check("", []) == []
    mock_review_forge.issue_comment.assert_called_once_with(
        7,
        get_config().language.message("review.passed", step="cp2"),
    )


def test_rereview_pass_comment_carries_previous_findings(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    """Refs #10450 — re-review PASS comment includes previous_findings."""
    gate = ReviewGate(
        _review_cfg(),
        "cp2",
        tmp_path,
        {"issue_number": "7", "previous_findings": "- old finding"},
    )
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ):
        assert gate.check("", []) == []
    expected = get_config().language.message(
        "review.passed_rereview",
        step="cp2",
        findings="- old finding",
    )
    mock_review_forge.issue_comment.assert_called_once_with(7, expected)
    assert "- old finding" in mock_review_forge.issue_comment.call_args.args[1]


def test_pass_body_update_error_returns_write_failed(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    """Refs #10450 — issue_update failure yields write_failed without comment."""
    ac = get_config().sections["acceptance_criteria"]
    mock_review_forge.issue_get.return_value = {
        "body": f"## {ac}\n\n- [ ] a\n",
    }
    mock_review_forge.issue_update.side_effect = RuntimeError(
        "GITHUB_TOKEN is not set"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "7"})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.write_failed"
    assert "GITHUB_TOKEN is not set" in vs[0].message
    mock_review_forge.issue_comment.assert_not_called()


def test_pass_comment_error_returns_write_failed(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    """Refs #10450 — issue_comment failure yields write_failed."""
    mock_review_forge.issue_comment.side_effect = RuntimeError("403 Forbidden")
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "7"})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.write_failed"
    assert "403 Forbidden" in vs[0].message


def test_pass_without_issue_number_returns_write_failed(tmp_path: Path) -> None:
    """Refs #10450 — PASS without issue_number does not call forge."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ):
        with patch("issuesmith.gates.review.get_forge") as mock_get_forge:
            vs = gate.check("", [])
    mock_get_forge.assert_not_called()
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.write_failed"


def test_fail_does_not_write_to_issue(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    """Refs #10450 — FAIL does not update the Issue body or comment."""
    stdout = (
        "```ghdag\n"
        "status: failed\n"
        "code: CP2\n"
        "problems:\n"
        "  - bad\n"
        "```\n"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "7"})
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2"
    mock_review_forge.issue_update.assert_not_called()
    mock_review_forge.issue_comment.assert_not_called()


def test_write_failed_is_non_repairable() -> None:
    """Refs #10450 — write_failed cannot enter repair."""
    assert is_non_repairable_rule_id("review.cp2.write_failed") is True


def test_check_propagates_retry_signal(tmp_path: Path) -> None:
    gate = ReviewGate(_review_cfg(), "x", tmp_path, {})
    sig = RetrySignal(reason=RetryReason.QUOTA_PAUSED)
    with patch("issuesmith.engine.run_guarded_output", side_effect=sig):
        with pytest.raises(RetrySignal):
            gate.check("", [])


def test_check_propagates_engine_transient_retry_signal(tmp_path: Path) -> None:
    """Refs #7397 — review gate forwards guarded-order ENGINE_TRANSIENT retries."""
    gate = ReviewGate(_review_cfg(), "x", tmp_path, {})
    sig = RetrySignal(reason=RetryReason.ENGINE_TRANSIENT)
    with patch("issuesmith.engine.run_guarded_output", side_effect=sig):
        with pytest.raises(RetrySignal) as exc_info:
            gate.check("", [])
    assert exc_info.value.reason is RetryReason.ENGINE_TRANSIENT


_T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return _T0 if tz is None else _T0.astimezone(tz)


def _patch_review_template_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "cp2.md").write_text("order", encoding="utf-8")
    cfg = MagicMock()
    cfg.paths.template_dir = tmp_path
    monkeypatch.setattr("issuesmith.gates.review.get_config", lambda: cfg)


def test_check_empty_output_raises_engine_transient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7397 AC1 — exit 0 with empty stdout schedules ENGINE_TRANSIENT via review."""
    _patch_review_template_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "issuesmith.engine._GUARDED_TRANSIENT_STATE_FILE",
        tmp_path / "engine-transient-retries.json",
    )
    monkeypatch.setenv("GHDAG_TASK_UUID", "review-empty-out")
    monkeypatch.setattr("issuesmith.engine.datetime", _FixedDatetime)
    quota_gate = MagicMock()
    monkeypatch.setattr("issuesmith.engine.task_quota", lambda state_path: quota_gate)
    monkeypatch.setattr(
        "issuesmith.engine._execute",
        lambda *args, **kwargs: _EngineProcess(
            args=[],
            returncode=0,
            stdout="",
            stderr="",
            failure_class=None,
            engine_used="codex",
        ),
    )
    monkeypatch.setattr(
        "issuesmith.engine._render_template", lambda *args, **kwargs: "order"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    with pytest.raises(RetrySignal) as exc_info:
        gate.check("", [])
    assert exc_info.value.reason is RetryReason.ENGINE_TRANSIENT
    assert exc_info.value.after == _T0 + timedelta(seconds=_ENGINE_TRANSIENT_PAUSE_SEC)
    report_kwargs = quota_gate.report.call_args.kwargs
    assert report_kwargs["engine"] == "codex"
    assert report_kwargs["status"] == "paused"
    assert report_kwargs["reason"] == "engine_transient: empty_output"


def test_check_unclassified_failure_raises_engine_transient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7397 AC2 — unclassified non-zero exit schedules ENGINE_TRANSIENT."""
    _patch_review_template_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "issuesmith.engine._GUARDED_TRANSIENT_STATE_FILE",
        tmp_path / "engine-transient-retries.json",
    )
    monkeypatch.setenv("GHDAG_TASK_UUID", "review-unclassified")
    monkeypatch.setattr("issuesmith.engine.datetime", _FixedDatetime)
    quota_gate = MagicMock()
    monkeypatch.setattr("issuesmith.engine.task_quota", lambda state_path: quota_gate)
    monkeypatch.setattr(
        "issuesmith.engine._execute",
        lambda *args, **kwargs: _EngineProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="",
            failure_class=None,
            engine_used="codex",
        ),
    )
    monkeypatch.setattr(
        "issuesmith.engine._render_template", lambda *args, **kwargs: "order"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    with pytest.raises(RetrySignal):
        gate.check("", [])
    assert (
        quota_gate.report.call_args.kwargs["reason"]
        == "engine_transient: unclassified_failure"
    )


def test_check_transient_over_limit_returns_engine_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7397 AC3 — after retry cap, review maps empty output to engine_error."""
    _patch_review_template_dir(monkeypatch, tmp_path)
    state_path = tmp_path / "engine-transient-retries.json"
    monkeypatch.setattr("issuesmith.engine._GUARDED_TRANSIENT_STATE_FILE", state_path)
    task_uuid = "review-over-limit"
    monkeypatch.setenv("GHDAG_TASK_UUID", task_uuid)
    monkeypatch.setattr("issuesmith.engine.datetime", _FixedDatetime)
    monkeypatch.setattr("issuesmith.engine.task_quota", lambda state_path: MagicMock())
    monkeypatch.setattr(
        "issuesmith.engine._execute",
        lambda *args, **kwargs: _EngineProcess(
            args=[],
            returncode=0,
            stdout="",
            stderr="",
            failure_class=None,
            engine_used="codex",
        ),
    )
    monkeypatch.setattr(
        "issuesmith.engine._render_template", lambda *args, **kwargs: "order"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    for _ in range(_GUARDED_TRANSIENT_MAX):
        with pytest.raises(RetrySignal):
            gate.check("", [])
    vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"
    assert vs[0].message == "review failed without output"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert f"{task_uuid}:cp2.md" not in state


_MALFORMED_CP2_REPLY = (
    "```ghdag\n"
    "status: failed\n"
    "code: CP2_FAIL\n"
    "problems:\n"
    "  - run: [scripts/start] と commands: を消す\n"
    "```\n"
)
_QUOTED_CP2_REPLY = (
    "```ghdag\n"
    "status: failed\n"
    "code: CP2_FAIL\n"
    "problems:\n"
    '  - "run: [scripts/start] と commands: を消す"\n'
    "```\n"
)


def test_check_malformed_reply_rewritten_returns_review_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10353 AC1 — malformed review reply is retried once then mapped to violations."""
    _patch_review_template_dir(monkeypatch, tmp_path)
    execute = MagicMock(
        side_effect=[
            _EngineProcess(
                args=[],
                returncode=0,
                stdout=_MALFORMED_CP2_REPLY,
                stderr="",
                failure_class=None,
                engine_used="codex",
            ),
            _EngineProcess(
                args=[],
                returncode=0,
                stdout=_QUOTED_CP2_REPLY,
                stderr="",
                failure_class=None,
                engine_used="codex",
            ),
        ]
    )
    monkeypatch.setattr("issuesmith.engine._execute", execute)
    monkeypatch.setattr(
        "issuesmith.engine._render_template", lambda *args, **kwargs: "order"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    vs = gate.check("", [])
    assert execute.call_count == 2
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2"
    assert vs[0].message == "run: [scripts/start] と commands: を消す"


def test_check_malformed_reply_twice_returns_engine_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10353 AC4 — twice-unparseable review reply yields engine_error."""
    _patch_review_template_dir(monkeypatch, tmp_path)
    execute = MagicMock(
        side_effect=[
            _EngineProcess(
                args=[],
                returncode=0,
                stdout=_MALFORMED_CP2_REPLY,
                stderr="",
                failure_class=None,
                engine_used="codex",
            ),
            _EngineProcess(
                args=[],
                returncode=0,
                stdout=_MALFORMED_CP2_REPLY,
                stderr="",
                failure_class=None,
                engine_used="codex",
            ),
        ]
    )
    monkeypatch.setattr("issuesmith.engine._execute", execute)
    monkeypatch.setattr(
        "issuesmith.engine._render_template", lambda *args, **kwargs: "order"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    vs = gate.check("", [])
    assert execute.call_count == 2
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"


def test_check_readable_reply_not_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10353 AC5 — readable failed reply is not retried."""
    _patch_review_template_dir(monkeypatch, tmp_path)
    execute = MagicMock(
        return_value=_EngineProcess(
            args=[],
            returncode=0,
            stdout=_QUOTED_CP2_REPLY,
            stderr="",
            failure_class=None,
            engine_used="codex",
        )
    )
    monkeypatch.setattr("issuesmith.engine._execute", execute)
    monkeypatch.setattr(
        "issuesmith.engine._render_template", lambda *args, **kwargs: "order"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    gate.check("", [])
    execute.assert_called_once()


def test_check_failure_marker_still_returns_review_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7397 AC4 — structured CP2_FAIL output stays review.cp2, not engine_error."""
    _patch_review_template_dir(monkeypatch, tmp_path)
    stdout = (
        "```ghdag\n"
        "status: failed\n"
        "code: CP2_FAIL\n"
        "problems:\n"
        "  - bad thing\n"
        "```\n"
    )
    monkeypatch.setattr(
        "issuesmith.engine._execute",
        lambda *args, **kwargs: _EngineProcess(
            args=[],
            returncode=0,
            stdout=stdout,
            stderr="",
            failure_class=None,
            engine_used="codex",
        ),
    )
    monkeypatch.setattr(
        "issuesmith.engine._render_template", lambda *args, **kwargs: "order"
    )
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2"
    assert vs[0].message == "bad thing"


def test_check_issue_body_fetch_failure_still_returns_engine_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #7397 AC5 — issue body fetch failure is engine_error, not transient retry."""
    template = tmp_path / "cp2.md"
    template.write_text("$issue_body_file\n", encoding="utf-8")
    cfg = MagicMock()
    cfg.paths.template_dir = tmp_path
    monkeypatch.setattr("issuesmith.gates.review.get_config", lambda: cfg)
    monkeypatch.setattr(
        "issuesmith.ops.dispatch.fetch_issue_inputs",
        lambda parsed: ("", []),
    )
    execute = MagicMock()
    monkeypatch.setattr("issuesmith.engine._execute", execute)
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "99"})
    vs = gate.check("", [])
    execute.assert_not_called()
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"


def test_evaluate_requires_propagates_retry_signal() -> None:
    gate = MagicMock()
    gate.check.side_effect = RetrySignal(reason=RetryReason.QUOTA_PAUSED)
    with pytest.raises(RetrySignal):
        evaluate_requires({"review": gate}, "", [])


def test_evaluate_requires_gate_error_on_value_error() -> None:
    gate = MagicMock()
    gate.check.side_effect = ValueError("boom")
    result = evaluate_requires({"review": gate}, "", [])
    assert result.gate_error is not None


def test_build_review_gate_missing_step_id(tmp_path: Path) -> None:
    ctx = GateBuildContext(
        worktree_path=tmp_path,
        allow_paths=[],
        base_branch="main",
    )
    with pytest.raises(GateBuildError):
        build_review_gate(ctx)


def test_build_review_gate_missing_review_config(tmp_path: Path) -> None:
    ctx = GateBuildContext(
        worktree_path=tmp_path,
        allow_paths=[],
        base_branch="main",
        step_id="missing",
    )
    with pytest.raises(GateBuildError):
        build_review_gate(ctx)


_FILL_LINE = (
    "[issuesmith-review] step=cp2 optional variables missing from order, "
    "filled empty: execution_constraints"
)


def _optional_cfg(*names: str) -> ReviewConfig:
    return ReviewConfig(
        role="review",
        template="cp2.md",
        success_status="CP2_PASS",
        failure_status="CP2_FAIL",
        optional_variables=names,
    )


def _run_check(gate: ReviewGate) -> list[str]:
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ) as mock_run:
        assert gate.check("", []) == []
    return mock_run.call_args.args[2]


def test_check_does_not_override_passed_optional_variable(
    tmp_path: Path, capsys, mock_review_forge: MagicMock
) -> None:
    gate = ReviewGate(
        _optional_cfg("execution_constraints"),
        "cp2",
        tmp_path,
        {"issue_number": "1", "execution_constraints": "abc"},
    )
    variables = _run_check(gate)
    assert "execution_constraints=abc" in variables
    assert "execution_constraints=" not in variables
    assert "optional variables missing" not in capsys.readouterr().err


def test_check_does_not_fill_unlisted_variable(
    tmp_path: Path, mock_review_forge: MagicMock
) -> None:
    gate = ReviewGate(
        _optional_cfg("execution_constraints"), "cp2", tmp_path, {"issue_number": "1"}
    )
    variables = _run_check(gate)
    assert not any(v.startswith("other_var=") for v in variables)


def test_check_first_round_passes_empty_previous_findings(
    tmp_path: Path, capsys, mock_review_forge: MagicMock
) -> None:
    """Refs #9041 AC1 — first review passes empty previous_findings and repair_diff."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {"issue_number": "1"})
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ) as mock_run:
        assert gate.check("", []) == []
    variables = mock_run.call_args.args[2]
    assert "previous_findings=" in variables
    assert "repair_diff=" in variables
    assert "optional variables missing" not in capsys.readouterr().err


def test_check_engine_error_for_unstructured_stdout(tmp_path: Path) -> None:
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    stdout = '{"type":"thread.started","thread_id":"abc"}\n'
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"
    assert vs[0].auto_fixable is False
    assert "review engine exited 1:" in vs[0].message
    assert stdout.strip() in vs[0].message


def test_check_engine_error_empty_stdout(tmp_path: Path) -> None:
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, "")):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"
    assert vs[0].message == "review failed without output"


@pytest.mark.parametrize(
    ("diff_lines", "unchecked", "expected_tier"),
    [
        (4, 0, "light"),
        (5, 0, "heavy"),
        (0, 1, "heavy"),
        (DIFF_LINES_FALLBACK, 0, "heavy"),
    ],
)
def test_check_pr_diff_tier_uses_diff_boundary_and_ac_state(
    tmp_path: Path,
    mock_review_forge: MagicMock,
    diff_lines: int,
    unchecked: int,
    expected_tier: str,
) -> None:
    """Refs sumipan/nexus#7400 AC1 — pr_diff step tier selects review engine tier."""
    tier_cfg = TierConfig(kind="pr_diff", light_max_diff_lines=5)
    gate = ReviewGate(
        _review_cfg(),
        "review",
        tmp_path,
        {"issue_number": "1"},
        tier_cfg=tier_cfg,
        base_branch="main",
    )
    body = (
        "## Acceptance Criteria\n\n- [ ] item\n"
        if unchecked
        else ""
    )
    fallback = "diff_failed" if diff_lines == DIFF_LINES_FALLBACK else None
    with patch(
        "issuesmith.gates.review._worktree_diff_lines",
        return_value=(diff_lines, fallback),
    ):
        with patch(
            "issuesmith.engine.run_guarded_output",
            return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
        ) as mock_run:
            assert gate.check(body, []) == []
    assert mock_run.call_args.kwargs["tier"] == expected_tier


@pytest.mark.parametrize(
    ("numstat", "expected"),
    [
        ("1\t2\tsrc/a.py\n-\t-\tasset.bin\n", (3, None)),
        ("1\t2\n", (DIFF_LINES_FALLBACK, "invalid_numstat")),
        ("-1\t2\tsrc/a.py\n", (DIFF_LINES_FALLBACK, "invalid_numstat")),
        ("x\t2\tsrc/a.py\n", (DIFF_LINES_FALLBACK, "invalid_numstat")),
    ],
)
def test_worktree_diff_lines_rejects_malformed_numstat(
    tmp_path: Path,
    numstat: str,
    expected: tuple[int, str | None],
) -> None:
    proc = MagicMock(returncode=0, stdout=numstat)
    with patch("issuesmith.gates.review.subprocess.run", return_value=proc):
        assert _worktree_diff_lines(tmp_path, "main") == expected


@pytest.mark.parametrize(
    "tier_cfg",
    [None, TierConfig(kind="design_doc")],
)
def test_check_without_pr_diff_tier_preserves_review_tier(
    tmp_path: Path,
    mock_review_forge: MagicMock,
    tier_cfg: TierConfig | None,
) -> None:
    """Refs sumipan/nexus#8461 — non-pr_diff step tier passes None to the review engine."""
    gate = ReviewGate(
        _review_cfg(), "x", tmp_path, {"issue_number": "1"}, tier_cfg=tier_cfg
    )
    with patch(
        "issuesmith.engine.run_guarded_output",
        return_value=(0, "PIPELINE_STATUS: CP2_PASS\n"),
    ) as mock_run:
        assert gate.check("", []) == []
    assert mock_run.call_args.kwargs["tier"] is None


def test_check_fail_maps_reply_block_problems_to_review_violations(
    tmp_path: Path,
) -> None:
    """Refs #8166 — failed reply block problems become review.<step_id> violations."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    stdout = (
        "```ghdag\n"
        "status: failed\n"
        "code: CP2\n"
        "problems:\n"
        "  - scope leak\n"
        "  - missing test\n"
        "```\n"
    )
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert [v.message for v in vs] == ["scope leak", "missing test"]
    assert all(v.rule_id == "review.cp2" for v in vs)


def test_check_invalid_reply_block_returns_engine_error_with_code(
    tmp_path: Path,
) -> None:
    """Refs #8166 — unparseable reply block yields review.<step_id>.engine_error."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    stdout = (
        "```ghdag\n"
        "status: failed\n"
        "problems: not-a-list\n"
        "```\n"
    )
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"
    assert "REPLY_BLOCK_INVALID" in vs[0].message


def test_check_failed_reply_without_problems_is_reply_invalid(
    tmp_path: Path,
) -> None:
    """Refs #8200 AC2 — failed block without problems is reply_invalid, not heading bullets."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    stdout = (
        "Problems:\n"
        "- legacy finding\n"
        "```ghdag\n"
        "status: failed\n"
        "code: CP2\n"
        "```\n"
    )
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.reply_invalid"
    assert "legacy finding" not in vs[0].message


def test_check_heading_bullets_without_reply_block_is_engine_error(
    tmp_path: Path,
) -> None:
    """Refs #8200 AC3 — Problems heading without reply block is engine_error."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    stdout = "Problems:\n- bad thing\nPIPELINE_STATUS: CP2_FAIL\n"
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"


def test_check_reply_block_problems_ignore_legacy_heading_bullets(
    tmp_path: Path,
) -> None:
    """Refs #8166 — structured block problems supersede Problems: bullets."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    stdout = (
        "Problems:\n"
        "- ignore me\n"
        "```ghdag\n"
        "status: failed\n"
        "code: CP2\n"
        "problems:\n"
        "  - structured only\n"
        "```\n"
    )
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert [v.message for v in vs] == ["structured only"]


def test_check_ok_reply_block_with_problems_returns_reply_block_invalid(
    tmp_path: Path,
) -> None:
    """Refs #8166 — status: ok with problems yields engine_error with ghdag hint."""
    gate = ReviewGate(_review_cfg(), "cp2", tmp_path, {})
    stdout = (
        "```ghdag\n"
        "status: ok\n"
        "code: CP2_PASS\n"
        "problems:\n"
        "  - x\n"
        "```\n"
    )
    with patch("issuesmith.engine.run_guarded_output", return_value=(1, stdout)):
        vs = gate.check("", [])
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2.engine_error"
    assert "REPLY_BLOCK_INVALID" in vs[0].message
    assert "status: failed" in vs[0].message


def test_bundled_review_prompt_uses_rereview_variables() -> None:
    """Refs #9041 AC5 — bundled review.md substitutes previous_findings and repair_diff."""
    import string

    import issuesmith.gates.review as review_mod

    review_md = (
        Path(review_mod.__file__).resolve().parents[1]
        / "lines/develop/files/workflows/develop/prompts/review.md"
    )
    text = review_md.read_text(encoding="utf-8")
    rendered = string.Template(text).substitute(
        issue_body="body",
        diff="full-diff",
        previous_findings="- X finding",
        repair_diff="D-marker",
    )
    assert "- X finding" in rendered
    assert "D-marker" in rendered


def _git_run(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _git_head(cwd: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _git_remote_branch(cwd: Path, branch: str) -> str:
    proc = subprocess.run(
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts:
            return parts[0]
    return ""


def _make_pushed_worktree(
    tmp_path: Path, branch: str = "feat/x"
) -> tuple[Path, Path, str]:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "clone", str(bare), str(worktree)], check=True, capture_output=True
    )
    _git_run(worktree, "config", "user.email", "t@example.com")
    _git_run(worktree, "config", "user.name", "T")
    tracked = worktree / "tracked.txt"
    tracked.write_text("baseline\n", encoding="utf-8")
    _git_run(worktree, "add", "tracked.txt")
    _git_run(worktree, "commit", "-m", "init")
    _git_run(worktree, "checkout", "-b", branch)
    _git_run(worktree, "push", "-u", "origin", branch)
    return worktree, bare, _git_head(worktree)


def _patch_real_review_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_review_template_dir(monkeypatch, tmp_path)
    monkeypatch.setattr("issuesmith.engine._record_task_metrics", lambda **kwargs: None)
    monkeypatch.setattr("issuesmith.engine.task_quota", lambda _path: MagicMock())
    monkeypatch.setattr("issuesmith.engine._resolve_timeout_sec", lambda _role: 600.0)
    monkeypatch.setattr("issuesmith.engine.time.sleep", lambda *_a, **_k: None)
    codex_model = "gpt-5.6-terra"
    monkeypatch.setattr(
        "issuesmith.engine.HEAVY_ROUTES",
        {"review": (("codex", codex_model),)},
    )
    monkeypatch.setattr("issuesmith.engine.LIGHT_ROUTES", {"review": None})
    monkeypatch.setattr("issuesmith.engine.ROLE_ENGINES", {"review": ("codex",)})
    monkeypatch.setattr(
        "issuesmith.engine.DEFAULT_TIMEOUTS",
        {"review": 600.0},
    )
    monkeypatch.setattr(
        "issuesmith.engine.load_state",
        lambda: {"review": {"engine": "codex", "light_model": codex_model}},
    )
    monkeypatch.setattr(
        "issuesmith.engine.resolve",
        lambda _role, tier=None: RoleSelection(engine="codex", model=codex_model),
    )


def _codex_jsonl(body: str) -> str:
    lines = [
        '{"type":"thread.started","thread_id":"fake-review"}',
        (
            '{"type":"item.completed","item":{"type":"agent_message","text":'
            + json.dumps(body)
            + "}}"
        ),
        '{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}',
    ]
    return "\n".join(lines) + "\n"


def _install_fake_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(script, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def _codex_pass_body() -> str:
    return "```ghdag\nstatus: ok\ncode: CP2_PASS\n```\n"


def _codex_pass_tail() -> str:
    return f"cat <<'EOF'\n{_codex_jsonl(_codex_pass_body())}EOF\nexit 0\n"


def _codex_fail_tail() -> str:
    block = (
        "```ghdag\n"
        "status: failed\n"
        "code: CP2_FAIL\n"
        "problems:\n"
        "  - x\n"
        "```\n"
    )
    return f"cat <<'EOF'\n{_codex_jsonl(block)}EOF\nexit 1\n"


def test_check_fail_with_review_commit_reverts_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10369 AC1 — failed review commit is reverted; findings stay."""
    worktree, _bare, pre = _make_pushed_worktree(tmp_path)
    script = (
        "#!/bin/sh\n"
        'echo "review" >> tracked.txt\n'
        "git add tracked.txt\n"
        "git commit -m review\n" + _codex_fail_tail()
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(_review_cfg(), "cp2", worktree, {"branch": "feat/x"})
    vs = gate.check("", [])
    assert _git_head(worktree) == pre
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2"
    assert vs[0].message == "x"


def test_check_pass_with_review_commit_returns_violation_with_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10369 AC2 — pass after review commit yields reverted diff violation."""
    worktree, _bare, pre = _make_pushed_worktree(tmp_path)
    script = (
        "#!/bin/sh\n"
        "printf 'baseline \\n' > tracked.txt\n"
        "git add tracked.txt\n"
        "git commit -m review\n" + _codex_pass_tail()
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(_review_cfg(), "cp2", worktree, {"branch": "feat/x"})
    vs = gate.check("", [])
    assert _git_head(worktree) == pre
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2"
    assert vs[0].auto_fixable is False
    assert vs[0].message.startswith(
        "review passed but changed the branch; the change was reverted."
    )
    assert "tracked.txt" in vs[0].message
    assert gate.reverted is not None
    assert gate.reverted.verdict == "pass"


def test_check_review_push_reverts_remote_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10369 AC3 — review push is force-reverted on the bare remote."""
    worktree, _bare, pre = _make_pushed_worktree(tmp_path)
    script = (
        "#!/bin/sh\n"
        'echo "remote" >> tracked.txt\n'
        "git add tracked.txt\n"
        "git commit -m review\n"
        "git push origin HEAD:refs/heads/feat/x\n" + _codex_pass_tail()
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(_review_cfg(), "cp2", worktree, {"branch": "feat/x"})
    gate.check("", [])
    assert _git_head(worktree) == pre
    assert _git_remote_branch(worktree, "feat/x") == pre
    assert gate.reverted is not None
    assert gate.reverted.remote_reverted is True


def test_check_remote_moved_elsewhere_returns_revert_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10369 AC4 — foreign remote tip yields revert_failed."""
    worktree, bare, pre = _make_pushed_worktree(tmp_path)
    intruder = tmp_path / "intruder"
    subprocess.run(["git", "clone", str(bare), str(intruder)], check=True, capture_output=True)
    _git_run(intruder, "config", "user.email", "t@example.com")
    _git_run(intruder, "config", "user.name", "T")
    (intruder / "other.txt").write_text("x\n", encoding="utf-8")
    _git_run(intruder, "checkout", "feat/x")
    _git_run(intruder, "add", "other.txt")
    _git_run(intruder, "commit", "-m", "other")
    other = _git_head(intruder)
    _git_run(intruder, "push", "origin", "feat/x")
    assert other not in (pre, "")
    script = (
        "#!/bin/sh\n"
        'echo "rv" >> tracked.txt\n'
        "git add tracked.txt\n"
        "git commit -m review\n" + _codex_pass_tail()
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(_review_cfg(), "cp2", worktree, {"branch": "feat/x"})
    vs = gate.check("", [])
    assert _git_remote_branch(worktree, "feat/x") == other
    assert any(v.rule_id == "review.cp2.revert_failed" for v in vs)


def test_check_pass_with_worktree_change_reverts_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10369 AC5 — dirty tracked files from review are restored on pass."""
    worktree, _bare, pre = _make_pushed_worktree(tmp_path)
    script = (
        "#!/bin/sh\n"
        'printf "baseline trailing" > tracked.txt\n' + _codex_pass_tail()
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(_review_cfg(), "cp2", worktree, {"branch": "feat/x"})
    vs = gate.check("", [])
    assert (worktree / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
    assert _git_head(worktree) == pre
    assert len(vs) == 1
    assert vs[0].rule_id == "review.cp2"


def test_check_skips_when_worktree_dirty_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_review_forge: MagicMock
) -> None:
    """Refs #10369 AC6 — pre-existing dirty worktree skips revert."""
    worktree, _bare, pre = _make_pushed_worktree(tmp_path)
    (worktree / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    script = (
        "#!/bin/sh\n"
        'echo "commit" >> tracked.txt\n'
        "git add tracked.txt\n"
        "git commit -m review\n" + _codex_pass_tail()
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(
        _review_cfg(),
        "cp2",
        worktree,
        {"branch": "feat/x", "issue_number": "1"},
    )
    vs = gate.check("", [])
    assert vs == []
    assert _git_head(worktree) != pre
    assert gate.reverted is None
    assert (
        (worktree / "tracked.txt").read_text(encoding="utf-8") == "dirty\ncommit\n"
    )


def test_check_keeps_untracked_files_created_by_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10369 AC7 — untracked files created during review are kept."""
    worktree, _bare, pre = _make_pushed_worktree(tmp_path)
    script = (
        "#!/bin/sh\n"
        'echo "scratch" > scratch.txt\n'
        'printf "baseline changed" > tracked.txt\n' + _codex_pass_tail()
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(_review_cfg(), "cp2", worktree, {"branch": "feat/x"})
    gate.check("", [])
    assert (worktree / "scratch.txt").read_text(encoding="utf-8") == "scratch\n"
    assert (worktree / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"


@pytest.mark.parametrize(
    ("tail", "expected_len", "expected_rule"),
    [
        (_codex_pass_tail, 0, None),
        (_codex_fail_tail, 1, "review.cp2"),
    ],
)
def test_check_without_branch_change_returns_reply_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_review_forge: MagicMock,
    tail: Callable[[], str],
    expected_len: int,
    expected_rule: str | None,
) -> None:
    """Refs #10369 AC8 — clean tree preserves pass/fail mapping without revert."""
    worktree, _bare, _pre = _make_pushed_worktree(tmp_path)
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, "#!/bin/sh\n" + tail())
    gate = ReviewGate(
        _review_cfg(),
        "cp2",
        worktree,
        {"branch": "feat/x", "issue_number": "1"},
    )
    vs = gate.check("", [])
    assert len(vs) == expected_len
    if expected_rule:
        assert vs[0].rule_id == expected_rule
    assert gate.reverted is None


def test_check_retry_signal_after_commit_reverts_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10369 AC9 — RetrySignal after review commit restores HEAD."""
    worktree, _bare, pre = _make_pushed_worktree(tmp_path)
    script = (
        "#!/bin/sh\n"
        'echo "r" >> tracked.txt\n'
        "git add tracked.txt\n"
        "git commit -m review\n"
        'printf "%s\\n" "Error: 429 Too Many Requests" >&2\n'
        "exit 1\n"
    )
    _patch_real_review_engine(monkeypatch, tmp_path)
    _install_fake_codex(tmp_path, monkeypatch, script)
    gate = ReviewGate(_review_cfg(), "cp2", worktree, {"branch": "feat/x"})
    with pytest.raises(RetrySignal):
        gate.check("", [])
    assert _git_head(worktree) == pre
    assert gate.reverted is None


def test_revert_failed_is_non_repairable() -> None:
    """Refs #10369 AC10 — revert_failed cannot enter repair."""
    assert is_non_repairable_rule_id("review.cp2.revert_failed") is True


def test_bundled_review_prompt_fail_example_has_problems() -> None:
    """Refs #8200 AC5 — bundled review.md fail example is a reply block with problems."""
    from ghdag.dag import parse_reply_block

    import issuesmith.gates.review as review_mod

    review_md = (
        Path(review_mod.__file__).resolve().parents[1]
        / "lines/develop/files/workflows/develop/prompts/review.md"
    )
    text = review_md.read_text(encoding="utf-8")
    assert "Problems:" not in text
    fail_idx = text.find("status: failed")
    assert fail_idx != -1
    fence = text.rfind("```ghdag", 0, fail_idx)
    block = parse_reply_block(text[fence:])
    assert block is not None
    assert block.status == "failed"
    assert len(block.problems) >= 1
