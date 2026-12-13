"""Tests for dispatch calling each step's ``run`` exactly once (#9805)."""
from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from issuesmith.config import StepConfig
from issuesmith.contract import StepContext, StepResult
from issuesmith.ops import dispatch

_STEP_MODULE = "issuesmith_test_dispatch_step_call"


@dataclass
class _RunRecord:
    call_count: int = 0
    positional_args: tuple[Any, ...] = ()
    keyword_args: dict[str, Any] | None = None


def _install_step(monkeypatch, run_fn) -> None:
    mod = types.ModuleType(_STEP_MODULE)
    mod.run = run_fn
    monkeypatch.setitem(sys.modules, _STEP_MODULE, mod)
    monkeypatch.setattr(dispatch, "_STEP_MODULES", {"p0": _STEP_MODULE})


def _run_dispatch() -> int:
    with patch("issuesmith.ops.dispatch.get_forge", return_value=MagicMock()):
        return dispatch.main(["p0", "base_branch=main"])


@pytest.mark.parametrize(
    ("signature", "expected_positional_len"),
    [
        ("two_args", 2),
        ("one_arg", 1),
    ],
    ids=["run_accepts_ctx_and_step", "run_accepts_ctx_only"],
)
def test_step_run_is_called_once_with_the_arguments_it_accepts(
    monkeypatch, signature, expected_positional_len
):
    """Refs #9805 AC1 — ``run`` is invoked once with the arguments its signature accepts."""
    record = _RunRecord()

    if signature == "two_args":

        def run(ctx: StepContext, step: StepConfig) -> StepResult:
            record.call_count += 1
            record.positional_args = (ctx, step)
            return StepResult(status="done", markers=["IMPL_DONE"])

    else:

        def run(ctx: StepContext) -> StepResult:
            record.call_count += 1
            record.positional_args = (ctx,)
            return StepResult(status="done", markers=["IMPL_DONE"])

    _install_step(monkeypatch, run)

    assert _run_dispatch() == 0
    assert record.call_count == 1
    assert len(record.positional_args) == expected_positional_len
    assert isinstance(record.positional_args[0], StepContext)
    if expected_positional_len == 2:
        assert isinstance(record.positional_args[1], StepConfig)


def test_type_error_inside_step_propagates_without_second_call(monkeypatch):
    """Refs #9805 AC2 — body ``TypeError`` is not retried via a second ``run(ctx)`` call."""
    record = _RunRecord()
    body_error = TypeError("raised by the step body")

    def run(ctx: StepContext, step: StepConfig | None = None) -> StepResult:
        record.call_count += 1
        raise body_error

    _install_step(monkeypatch, run)

    with pytest.raises(TypeError, match="raised by the step body"):
        _run_dispatch()
    assert record.call_count == 1
