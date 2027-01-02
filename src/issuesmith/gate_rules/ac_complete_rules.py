from __future__ import annotations

from issuesmith.config import get_config
from issuesmith.contract import (
    AC_CHECKBOX_RE,
    acceptance_criteria_section,
    acceptance_criteria_span,
)
from issuesmith.gate_registry import GATE_REGISTRY, Violation


def has_acceptance_criteria_section(body: str) -> bool:
    """Return whether the acceptance criteria section exists."""
    return acceptance_criteria_span(body) is not None


def get_unchecked_count(body: str) -> int:
    """Return the number of unchecked checkboxes in the acceptance criteria section."""
    section = acceptance_criteria_section(body)
    if section is None:
        return 0
    return sum(1 for m in AC_CHECKBOX_RE.finditer(section) if m.group(2) == " ")


class AcCompleteRules:
    def check(self, body: str, labels: list[str]) -> list[Violation]:
        ac = get_config().sections["acceptance_criteria"]
        if not has_acceptance_criteria_section(body):
            return [Violation(
                rule_id="ac_complete.ac_section_missing",
                severity="warn",
                message=f"## {ac} section not found",
                location=None,
                auto_fixable=False,
                fix_hint=None,
            )]

        unchecked = get_unchecked_count(body)
        if unchecked == 0:
            return []

        return [Violation(
            rule_id="ac_complete.unchecked_ac",
            severity="fail",
            message=f"{unchecked} unchecked item(s) remain in ## {ac}",
            location=None,
            auto_fixable=False,
            fix_hint=None,
        )]


GATE_REGISTRY["ac_complete"] = AcCompleteRules
