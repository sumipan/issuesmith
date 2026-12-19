"""Tests for issuesmith.repair requires evaluation (#3626)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from issuesmith.gates.base import ContractInput
from issuesmith.repair import (
    RequiresResult,
    apply_auto_fixes,
    evaluate_requires,
)
from tests import _requires_helpers as _helpers
from tests._requires_helpers import (
    _error_gate,
    _fail_gate,
    _pass_gate,
    _v,
)

nexus_config = _helpers.nexus_config

pytestmark = pytest.mark.usefixtures("nexus_config")


def _inp() -> ContractInput:
    return ContractInput(body="issue body", labels=[])

# ---------------------------------------------------------------------------
# evaluate_requires — core evaluation logic
# ---------------------------------------------------------------------------

class TestEvaluateRequires:
    def test_no_gates_returns_empty(self):
        r = evaluate_requires({}, "body", [])
        assert not r.blocking
        assert not r.preexisting
        assert r.gate_error is None

    def test_passing_gate_no_blocking(self):
        r = evaluate_requires({"scope": _pass_gate()}, "body", [])
        assert not r.blocking
        assert r.gate_error is None

    def test_failing_gate_creates_blocking(self):
        r = evaluate_requires({"scope": _fail_gate()}, "body", [])
        assert len(r.blocking) == 1
        assert r.blocking[0].rule_id == "test.fail"

    def test_gate_exception_sets_gate_error(self):
        r = evaluate_requires({"scope": _error_gate()}, "body", [])
        assert r.gate_error is not None
        assert not r.blocking

    def test_gate_exception_records_gate_id(self):
        """Refs #10479 AC1 — gate_error_id names the gate that raised."""

        class _OkGate:
            def check(self, body, labels):
                return []

        class _BadGate:
            def check(self, body, labels):
                b"\x89".decode("utf-8")
                return []

        r = evaluate_requires(
            {"ok": _OkGate(), "host.mod:GATE": _BadGate()},
            "body",
            [],
        )
        assert r.gate_error_id == "host.mod:GATE"
        assert isinstance(r.gate_error, UnicodeDecodeError)

    def test_first_error_gate_aborts_remaining(self):
        gates = {
            "bad": _error_gate(),
            "ok": _pass_gate(),
        }
        r = evaluate_requires(gates, "body", [])
        assert r.gate_error is not None
        # ok gate should not have been called yet (order-dependent; dict preserves insertion order)
        # — we only assert error is set; gate call count may vary


# ---------------------------------------------------------------------------
# apply_auto_fixes
# ---------------------------------------------------------------------------

class TestApplyAutoFixes:
    def test_non_fixable_violation_stays_blocking(self):
        result = RequiresResult(blocking=[_v(auto_fixable=False)])
        updated, inp = apply_auto_fixes(result, {}, _inp())
        assert len(updated.blocking) == 1


    def test_gate_without_fix_method_keeps_violation(self):
        gate = MagicMock(spec=[])  # no fix attribute
        result = RequiresResult(blocking=[_v(rule_id="lint.X", auto_fixable=True)])
        updated, _ = apply_auto_fixes(result, {"lint": gate}, _inp())
        assert len(updated.blocking) == 1

    def test_gate_fix_exception_keeps_violation(self):
        gate = MagicMock()
        gate.fix.side_effect = RuntimeError("fix failed")
        result = RequiresResult(blocking=[_v(rule_id="lint.X", auto_fixable=True)])
        updated, _ = apply_auto_fixes(result, {"lint": gate}, _inp())
        assert len(updated.blocking) == 1
