"""
design_lint_entry.py — design-lint pattern check gate entry point

The check logic is delegated to gate_rules.design_lint_rules.DesignLintRules.
"""

from __future__ import annotations

from issuesmith.gate_rules.design_lint_rules import DesignLintRules
from issuesmith.gate_rules.migration_plan_rules import MigrationPlanRules
from issuesmith.gate_rules.milestone_consistency import MilestoneConsistencyRules
from issuesmith.gate_rules.scope_breadth import ScopeBreadthRules
from issuesmith.gate_rules.scope_coupling import ScopeCouplingRules
from issuesmith.rule_ids import rule_id_matches


def check_gate(body: str, labels: list[str] | None = None) -> dict:
    """Return the design-lint gate verdict.

    For scope:migration Issues, design-lint also enforces the migration deterministic rules
    (steps, runtime state survey, migration verification test contract). The B1
    preflight is advisory (B1 does not fail on defects), so this is the enforcement
    point of the mechanical block.

    A contradiction between a split-plan pattern and scope:milestone is always checked
    regardless of labels (the missing label is itself the violation, so a conditional
    skip is not possible).

    Even when allow_paths exceeds the breadth gate, ScopeBreadthRules.check emits no
    violation and continues if it can narrow them deterministically from the changed
    files table + paths_must_exist (#3487). When narrowing happens, autofix_note /
    autofix_new_allow_paths hold the rewrite for callers that persist the Issue body.

    ScopeCouplingRules detects files missing from allow_paths and adds them with
    auto-widen (#3520). The coupling autofix wins over the breadth autofix.

    Returns:
        {"status": "PASS"|"FAIL", "reasons": list[str], "intentional_hold": bool,
         "autofix_note": str | None, "autofix_new_allow_paths": list[str] | None}
    """
    label_list = labels or []
    scope_rule = ScopeBreadthRules()
    coupling_rule = ScopeCouplingRules()
    violations = DesignLintRules().check(body, label_list)
    violations = violations + MilestoneConsistencyRules().check(body, label_list)
    violations = violations + scope_rule.check(body, label_list)
    violations = violations + coupling_rule.check(body, label_list)
    if "scope:migration" in label_list:
        violations = violations + MigrationPlanRules().check(body, label_list)
    reasons = [v.message for v in violations]
    intentional_hold = any(
        rule_id_matches(v.rule_id, "design_lint.intentional_hold") for v in violations
    )
    autofix_note = coupling_rule.autofix_note or scope_rule.autofix_note
    autofix_new_allow_paths = (
        coupling_rule.autofix_new_allow_paths or scope_rule.autofix_new_allow_paths
    )
    return {
        "status": "FAIL" if violations else "PASS",
        "reasons": reasons,
        "intentional_hold": intentional_hold,
        "autofix_note": autofix_note,
        "autofix_new_allow_paths": autofix_new_allow_paths,
    }


__all__ = ["check_gate"]
