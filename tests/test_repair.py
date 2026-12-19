"""Tests for requires evaluation severity handling in repair (#3922)."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from issuesmith.gate_registry import Violation
from issuesmith.repair import evaluate_requires


def _v(
    rule_id: str = "test.fail",
    *,
    severity: str = "fail",
    auto_fixable: bool = False,
) -> Violation:
    return Violation(
        rule_id=rule_id,
        severity=severity,
        message=f"{rule_id} message",
        location=None,
        auto_fixable=auto_fixable,
        fix_hint="fix it" if auto_fixable else None,
    )


def _pass_gate() -> MagicMock:
    g = MagicMock()
    g.check.return_value = []
    return g


def _warn_gate(rule_id: str = "tests.flaky") -> MagicMock:
    g = MagicMock()
    g.check.return_value = [_v(rule_id, severity="warn")]
    return g


class TestEvaluateRequiresSeverity:
    def test_warn_severity_not_blocking(self):
        r = evaluate_requires({"tests": _warn_gate()}, "body", [])
        assert not r.blocking
        assert len(r.warnings) == 1
        assert r.warnings[0].rule_id == "tests.flaky"
        assert r.warnings[0].severity == "warn"

    def test_fail_severity_still_blocking(self):
        g = MagicMock()
        g.check.return_value = [_v("tests.pytest_failure", severity="fail")]
        r = evaluate_requires({"tests": g}, "body", [])
        assert len(r.blocking) == 1
        assert not r.warnings


class TestEvaluateRequiresRetrySignal:
    def test_retry_signal_reraised(self):
        from issuesmith.engine import RetryReason, RetrySignal

        gate = MagicMock()
        gate.check.side_effect = RetrySignal(reason=RetryReason.QUOTA_PAUSED)
        with pytest.raises(RetrySignal):
            evaluate_requires({"g": gate}, "body", [])

    def test_other_exception_becomes_gate_error(self):
        gate = MagicMock()
        gate.check.side_effect = RuntimeError("broken gate")
        result = evaluate_requires({"g": gate}, "body", [])
        assert result.gate_error is not None


def test_apply_auto_fixes_keeps_incomplete_fix_blocking(
    command_repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10366 AC3 — incomplete lint fix stays blocking with source_gate."""
    from issuesmith.gates.base import ContractInput
    from issuesmith.gates.command import CommandLintGate
    from issuesmith.repair import _violation_fingerprint, apply_auto_fixes, evaluate_requires
    from tests.test_command_gates import _install_script, _load_config, _prefix_path

    _origin, clone = command_repo
    tools = _install_script(
        tmp_path,
        "lint.sh",
        """\
        #!/bin/sh
        cat state.txt
        exit 1
        """,
    )
    _install_script(
        tmp_path,
        "fix.sh",
        """\
        #!/bin/sh
        echo after-fix > state.txt
        exit 0
        """,
    )
    (clone / "state.txt").write_text("before-fix\n", encoding="utf-8")
    _load_config(tmp_path, monkeypatch)
    _prefix_path(tools, monkeypatch)
    gate = CommandLintGate(
        clone,
        [str(tools / "lint.sh")],
        [str(tools / "fix.sh")],
    )
    gates = {"lint": gate}
    result = evaluate_requires(gates, "", [])
    updated, _inp = apply_auto_fixes(result, gates, ContractInput(body=""))
    assert not updated.auto_fixed
    assert len(updated.blocking) == 1
    blocked = updated.blocking[0]
    assert blocked.rule_id == "lint.command_failure"
    assert blocked.auto_fixable is False
    assert "after-fix" in blocked.message
    assert updated.source_gate[_violation_fingerprint(blocked)] == "lint"


@pytest.fixture()
def command_repo(tmp_path: Path) -> tuple[Path, Path]:
    from tests.test_command_gates import _setup_repo

    return _setup_repo(tmp_path)


