"""Shared helpers for dispatch requires tests (#9915)."""

from __future__ import annotations

import sys
import types
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.andon import from_comment as _andon_from_comment_body
from issuesmith.config import StepConfig, reset_config_cache
from issuesmith.contract import Andon
from issuesmith.gate_registry import Violation
from tests.conftest import _write_nexus_config


def _v(rule_id: str = "test.fail", auto_fixable: bool = False) -> Violation:
    return Violation(
        rule_id=rule_id,
        severity="fail",
        message="test violation",
        location=None,
        auto_fixable=auto_fixable,
        fix_hint="fix it" if auto_fixable else None,
    )


def _pass_gate() -> MagicMock:
    g = MagicMock()
    g.check.return_value = []
    g.fix.side_effect = lambda inp: inp
    return g


def _fail_gate(rule_id: str = "test.fail", auto_fixable: bool = False) -> MagicMock:
    g = MagicMock()
    g.check.return_value = [_v(rule_id, auto_fixable)]
    g.fix.side_effect = lambda inp: inp
    return g


def _error_gate(exc: Exception | None = None) -> MagicMock:
    g = MagicMock()
    g.check.side_effect = exc or RuntimeError("gate exploded")
    return g


class _RecordingForge:
    def __init__(self) -> None:
        self.issue_comments: list[tuple[int, str]] = []
        self.issue_updates: list[tuple[int, dict]] = []

    def issue_comment(self, issue: int, body: str) -> dict:
        self.issue_comments.append((issue, body))
        return {"id": 1, "body": body}

    def issue_update(self, issue: int, **kwargs) -> dict:
        self.issue_updates.append((issue, kwargs))
        return {}


_REPAIR_BOUNDARY_MODULE = "issuesmith_test_dispatch_requires_repair_boundary"


class RepairStepBoundary:
    """Records repair-step launches via a fake module at resolve_step_config boundary."""

    def __init__(self) -> None:
        self.launches: list = []
        self.andon: Andon | None = None
        self.side_effect: BaseException | None = None
        self.on_run = None

    def _install_module(self) -> None:
        boundary = self

        def run(ctx, step=None):
            from issuesmith.contract import StepResult

            if boundary.side_effect is not None:
                raise boundary.side_effect
            boundary.launches.append(ctx)
            if boundary.on_run is not None:
                boundary.on_run(ctx)
            if boundary.andon is not None:
                return StepResult.from_andon(boundary.andon)
            return StepResult(status="done", markers=["REPAIR_DONE"])

        mod = types.ModuleType(_REPAIR_BOUNDARY_MODULE)
        mod.run = run
        sys.modules[_REPAIR_BOUNDARY_MODULE] = mod


@contextmanager
def stand_in_repair_step(boundary: RepairStepBoundary | None = None, **kwargs):
    """Patch resolve_step_config so the repair step runs a test-local fake module."""
    from issuesmith.ops import dispatch as dispatch_mod

    b = boundary if boundary is not None else RepairStepBoundary()
    if "andon" in kwargs:
        b.andon = kwargs["andon"]
    if "side_effect" in kwargs:
        b.side_effect = kwargs["side_effect"]
    b._install_module()
    real_resolve = dispatch_mod.resolve_step_config

    def resolve(step_id: str):
        if step_id == "repair":
            return StepConfig(module=_REPAIR_BOUNDARY_MODULE)
        return real_resolve(step_id)

    with patch("issuesmith.ops.dispatch.resolve_step_config", side_effect=resolve):
        yield b


def _raised_andons(forge: _RecordingForge):
    out = []
    for _, body in forge.issue_comments:
        parsed = _andon_from_comment_body(body)
        if parsed is not None:
            out.append(parsed)
    return out
@pytest.fixture
def nexus_config(monkeypatch, tmp_path):
    """Nexus declaration for importing test modules; conftest applies it by module name."""
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(_write_nexus_config(tmp_path)))
    reset_config_cache()

def _make_ctx(issue: str = "42") -> dict:
    return {
        "issue_number": issue,
        "workflow_name": "issuesmith",
        "base_branch": "main",
    }
