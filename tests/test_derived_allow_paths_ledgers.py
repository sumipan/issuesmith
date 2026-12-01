"""Derived allow_paths: ledger guard and pr_scope (#4791)."""

from __future__ import annotations

from pathlib import Path

from issuesmith.gates.pr_scope import PrScopeGate
from issuesmith.gates.worktree import check_derived_test_guard
from tests import test_derived_allow_paths as _base
from tests.test_derived_allow_paths import _LEDGER, _write

_derived_config = _base._derived_config
ledger_repo = _base.ledger_repo

_LEDGER_GLOBS = ["tests/conventions/known_*.txt"]


def _ledger_guard(root: Path, content: str) -> list:
    _write(root, {_LEDGER: content})
    return check_derived_test_guard(root, "main", [_LEDGER], ledger_globs=_LEDGER_GLOBS)


def test_ledger_guard_delete_line_ok(ledger_repo: Path) -> None:
    assert _ledger_guard(ledger_repo, "alpha\nbeta\n") == []


def test_ledger_guard_reorder_ok(ledger_repo: Path) -> None:
    assert _ledger_guard(ledger_repo, "gamma\n  alpha\nbeta\n\n") == []


def test_ledger_guard_missing_file_ok(ledger_repo: Path) -> None:
    (ledger_repo / _LEDGER).unlink()
    assert check_derived_test_guard(
        ledger_repo, "main", [_LEDGER], ledger_globs=_LEDGER_GLOBS
    ) == []


def test_ledger_guard_added_line_grew(ledger_repo: Path) -> None:
    violations = _ledger_guard(ledger_repo, "alpha\nbeta\ndelta\n")
    assert [v.rule_id for v in violations] == ["derived_allow.ledger_grew"]
    assert violations[0].severity == "fail"
    assert violations[0].auto_fixable is False
    assert violations[0].location == _LEDGER
    assert "delta" in violations[0].message


def test_ledger_pr_scope_delete_only_passes(ledger_repo: Path, _derived_config) -> None:
    _derived_config(None)
    _write(ledger_repo, {_LEDGER: "alpha\nbeta\n"})
    gate = PrScopeGate(
        ledger_repo, ["src/pkg/gamma.py"], "main", derived_allow_paths=[_LEDGER],
    )
    assert gate.check("", []) == []


def test_ledger_pr_scope_added_line_grew(ledger_repo: Path, _derived_config) -> None:
    _derived_config(None)
    _write(ledger_repo, {_LEDGER: "alpha\nbeta\ngamma\ndelta\n"})
    gate = PrScopeGate(
        ledger_repo, ["src/pkg/gamma.py"], "main", derived_allow_paths=[_LEDGER],
    )
    assert [v.rule_id for v in gate.check("", [])] == ["derived_allow.ledger_grew"]
