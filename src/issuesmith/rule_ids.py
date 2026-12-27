"""Old rule ids that configuration loading rejects, and their replacements."""

from __future__ import annotations

_LEGACY_RULE_IDS: dict[str, str] = {
    "b1_ac_format": "ac_format",
    "b1_migration": "migration_plan",
    "b1_milestone_subdesign": "milestone_subdesign",
    "b1_verify": "step_verify",
}


def legacy_rule_id_replacement(rule_id: str) -> str | None:
    """Return the new id for an old rule id or an ``<old>.`` prefix, else ``None``."""
    for old, new in _LEGACY_RULE_IDS.items():
        if rule_id == old or rule_id.startswith(old + "."):
            return new + rule_id[len(old) :]
    return None


__all__ = ["legacy_rule_id_replacement"]
