"""Requires evaluation and repair orchestration for completed steps (#3626).

When dispatch detects that a step completed with ``status == "done"``, this
module evaluates all gates declared in ``StepConfig.requires`` and:

  1. Checks each gate; classifies violations as preexisting (on base branch) vs
     blocking (new in this branch).
  2. Applies deterministic auto-fixes via ``Gate.fix()`` for auto_fixable
     violations (fix must only narrow, never widen).
  3. Returns a ``RequiresResult`` that dispatch uses to decide whether to
     proceed (emit markers), launch a repair step (LLM), or raise andon.

Repair-step launch and max_repairs bookkeeping live in ``ops/dispatch.py``
because they need the same raise_andon / RetrySignal machinery.
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from issuesmith.errors import IssuesmithError
from issuesmith.gate_registry import Violation

logger = logging.getLogger(__name__)


def _violation_fingerprint(v) -> tuple[str, str, str]:
    return (v.rule_id, v.location or "", v.message)


class AutoFixIncomplete(IssuesmithError, Exception):
    """Gate fix() ran but violations remain."""

    code = "FAILED"

    def __init__(self, remaining: list) -> None:
        self.remaining = remaining
        super().__init__("auto-fix incomplete")


@dataclass
class RequiresResult:
    """Result of one requires evaluation pass."""

    blocking: list = field(default_factory=list)    # violations that block progress
    preexisting: list = field(default_factory=list) # same violations on base branch
    warnings: list = field(default_factory=list)    # non-fail severity (e.g. tests.flaky)
    auto_fixed: list = field(default_factory=list)  # rule_ids auto-fixed this pass
    gate_error: Exception | None = None             # set if any gate raised
    gate_error_id: str = ""                         # gate id that set gate_error
    source_gate: dict[tuple[str, str, str], str] = field(default_factory=dict)


def evaluate_requires(
    gates: dict[str, Any],
    body: str,
    labels: list[str],
    *,
    preexisting_rule_ids: frozenset[str] = frozenset(),
) -> RequiresResult:
    """Call check() on each gate; classify results into blocking / preexisting.

    If any gate raises an exception the result has gate_error set and no
    violations — dispatch should treat this as andon(broken).
    """
    all_violations: list = []
    source_gate: dict[tuple[str, str, str], str] = {}
    for gate_id, gate in gates.items():
        try:
            vs = gate.check(body, labels)
            for v in vs:
                source_gate[_violation_fingerprint(v)] = gate_id
            all_violations.extend(vs)
        except Exception as exc:
            from issuesmith.engine import RetrySignal

            if isinstance(exc, RetrySignal):
                raise
            return RequiresResult(gate_error=exc, gate_error_id=gate_id)

    preexisting = [v for v in all_violations if v.rule_id in preexisting_rule_ids]
    non_preexisting = [
        v for v in all_violations if v.rule_id not in preexisting_rule_ids
    ]
    blocking = [
        v for v in non_preexisting if getattr(v, "severity", "fail") == "fail"
    ]
    warnings = [
        v for v in non_preexisting if getattr(v, "severity", "fail") != "fail"
    ]
    return RequiresResult(
        blocking=blocking,
        preexisting=preexisting,
        warnings=warnings,
        source_gate=source_gate,
    )


def apply_auto_fixes(
    result: RequiresResult,
    gates: dict[str, Any],
    inp: Any,
) -> tuple[RequiresResult, Any]:
    """Call gate.fix() for each auto_fixable blocking violation.

    Returns (updated RequiresResult, updated contract_input).  Violations whose
    gate has no fix() or whose fix() raises are kept in blocking.
    """
    still_blocking = []
    auto_fixed = list(result.auto_fixed)
    source_gate = dict(result.source_gate)

    for v in result.blocking:
        if not v.auto_fixable:
            still_blocking.append(v)
            continue
        gate_id = (v.rule_id or "").split(".")[0]
        gate = gates.get(gate_id)
        if gate is not None and hasattr(gate, "fix"):
            try:
                inp = gate.fix(inp)
                auto_fixed.append(v.rule_id)
                continue
            except AutoFixIncomplete as exc:
                for rv in exc.remaining:
                    replaced = replace(rv, auto_fixable=False, fix_hint=None)
                    still_blocking.append(replaced)
                    source_gate[_violation_fingerprint(replaced)] = gate_id
                continue
            except Exception as exc:
                logger.warning(
                    "auto-fix by gate %s for %s raised; violation stays blocking: %s",
                    gate_id,
                    v.rule_id,
                    exc,
                )
        still_blocking.append(v)

    updated = RequiresResult(
        blocking=still_blocking,
        preexisting=result.preexisting,
        warnings=result.warnings,
        auto_fixed=auto_fixed,
        source_gate=source_gate,
    )
    return updated, inp


def record_metrics(
    path: Path,
    event: str,
    step_id: str,
    issue_num: int,
    rule_ids: list[str] | None = None,
    *,
    origin: str | None = None,
    violations: Sequence[Violation] | None = None,
) -> None:
    """Append requires_check, requires_repair, or requires_waived to the metrics file."""
    from issuesmith.metrics_events import append_event, serialize_violations

    payload: dict = {"event": event, "step": step_id, "issue": issue_num}
    if rule_ids is not None:
        payload["rule_ids"] = rule_ids
    if origin is not None:
        payload["origin"] = origin
    if violations is not None:
        payload["violations"] = serialize_violations(violations)
    append_event(path, payload)


__all__ = [
    "AutoFixIncomplete",
    "RequiresResult",
    "evaluate_requires",
    "apply_auto_fixes",
    "record_metrics",
]
