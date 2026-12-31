"""Rule-class gate registry types (stdlib-only; no ghdag dependency).

The error class is imported lazily, only when a value is rejected.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


_SEVERITIES: tuple[str, ...] = ("fail", "warn")


@dataclass
class Violation:
    rule_id: str
    severity: str
    message: str
    location: str | None
    auto_fixable: bool
    fix_hint: str | None

    def __post_init__(self) -> None:
        if self.severity not in _SEVERITIES:
            from issuesmith.errors import InvalidValueError  # noqa: PLC0415

            raise InvalidValueError(
                f"invalid violation severity {self.severity!r} (rule_id {self.rule_id!r}); "
                "expected one of: fail, warn",
                hint='use severity="fail" for a blocking violation or severity="warn" for a warning',
            )


class GateRule(Protocol):
    def check(self, body: str, labels: list[str]) -> list[Violation]: ...


GATE_REGISTRY: dict[str, type[GateRule]] = {}

EXTERNAL_GATE_REF_RE = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")

_BUILTIN_GATE_IDS: tuple[str, ...] = (
    "ac_complete",
    "ac_contract",
    "ac_format",
    "allow_paths_forbidden",
    "base_freshness",
    "change_table_scope",
    "deps",
    "deps_format",
    "design_lint",
    "external_leak",
    "lint",
    "migration_plan",
    "milestone_consistency",
    "milestone_subdesign",
    "pin_bump",
    "pr_scope",
    "publish_diff",
    "review",
    "scope",
    "scope_breadth",
    "scope_coupling",
    "scope_size",
    "tests",
)


def _builtin_gate_rule_prefixes() -> dict[str, tuple[str, ...]]:
    prefixes: dict[str, tuple[str, ...]] = {
        gate_id: (gate_id,) for gate_id in _BUILTIN_GATE_IDS
    }
    prefixes["pr_scope"] = ("derived_allow", "pr_diff_scope", "pr_scope")
    prefixes["deps_format"] = ("deps",)
    prefixes["publish_diff"] = ("design_lint",)
    return prefixes


BUILTIN_GATE_RULE_PREFIXES: Mapping[str, tuple[str, ...]] = _builtin_gate_rule_prefixes()


def unknown_gate_hint() -> str:
    return "Known gate ids: " + ", ".join(sorted(BUILTIN_GATE_RULE_PREFIXES))


__all__ = [
    "BUILTIN_GATE_RULE_PREFIXES",
    "EXTERNAL_GATE_REF_RE",
    "Violation",
    "GateRule",
    "GATE_REGISTRY",
    "unknown_gate_hint",
]
