"""Derived allow_paths: ledger guard and pr_scope (#4791)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gates.pr_scope import PrScopeGate
from issuesmith.gates.worktree import check_derived_test_guard
from tests import test_derived_allow_paths as _base
from tests.test_derived_allow_paths import _LEDGER, _commit_all, _make_repo, _write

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


@pytest.fixture
def forbidden_jsonl_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clone = _make_repo(tmp_path, {
        "docs/lessons/issuesmith.jsonl": '{"a": 1}\n',
    })
    _write(clone, {"docs/lessons/issuesmith.jsonl": '{"a": 2}\n'})
    _commit_all(clone, "change ledger")
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(
        yaml.safe_dump({
            "repo": "example/repo",
            "forbidden_pr_paths": ["[!s]*.jsonl"],
            "derived_allow": {"enabled": True},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    return clone


def test_pr_scope_forbidden_skips_derived_guard(forbidden_jsonl_repo: Path) -> None:
    gate = PrScopeGate(
        forbidden_jsonl_repo,
        ["docs/lessons/issuesmith.jsonl"],
        "main",
        derived_allow_paths=["docs/lessons/issuesmith.jsonl"],
    )
    violations = gate.check("", [])
    assert len(violations) == 1
    assert violations[0].rule_id == "pr_diff_scope.forbidden_path"
