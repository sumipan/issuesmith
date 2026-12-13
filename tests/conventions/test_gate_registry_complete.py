"""Structural completeness tests for GATE_REGISTRY (#3671).

AC-2: verifies that:
  (a) gate_rules/*.py ids in the rule-class registry are in the unified GATE_REGISTRY
  (b) gates/worktree.py *Gate classes are all covered in GATE_REGISTRY
  (c) deps / scope / pr_scope / m2 are in GATE_REGISTRY
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import issuesmith.gate_rules  # noqa: F401 — register gate_rules side effects
from issuesmith.gate_registry import BUILTIN_GATE_RULE_PREFIXES
from issuesmith.gate_registry import GATE_REGISTRY as _RULE_REG
from issuesmith.gates import GATE_REGISTRY, STEP_BOUND_GATES
from tests.conventions._util import REPO_ROOT

_RULE_ID_LITERAL_RE = re.compile(
    r"""rule_id\s*=\s*f?(?P<q>['"])(?P<body>(?:\\.|(?!(?P=q)).)+)(?P=q)"""
)


def _rule_id_prefix(literal_body: str) -> str:
    head = literal_body.split(".", 1)[0]
    if "{" in head:
        head = head.split("{", 1)[0]
    return head.rstrip(".")


def _rule_id_literals_in_file(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [match.group("body") for match in _RULE_ID_LITERAL_RE.finditer(text)]

# ---------------------------------------------------------------------------
# (a) All rule-class gate_rules ids are in GATE_REGISTRY
# ---------------------------------------------------------------------------


def test_all_gate_rule_ids_in_registry() -> None:
    missing = [gid for gid in _RULE_REG if gid not in GATE_REGISTRY]
    assert not missing, (
        f"gate_rules ids registered in rule registry but missing from GATE_REGISTRY: {missing}"
    )
    assert GATE_REGISTRY["ac_format"].input_kind == "issue"


# ---------------------------------------------------------------------------
# (b) All *Gate classes in gates/worktree.py are covered
# ---------------------------------------------------------------------------


def test_all_worktree_gate_classes_in_registry() -> None:
    from issuesmith.gates.worktree import WORKTREE_GATES

    missing = [gid for gid in WORKTREE_GATES if gid not in GATE_REGISTRY]
    assert not missing, (
        f"WORKTREE_GATES keys missing from GATE_REGISTRY: {missing}"
    )


# ---------------------------------------------------------------------------
# (c) Core gate ids are present
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("gate_id", ["deps", "scope", "pr_scope", "ac_complete"])
def test_core_gate_ids_present(gate_id: str) -> None:
    assert gate_id in GATE_REGISTRY, f"core gate {gate_id!r} missing from GATE_REGISTRY"


def test_builtin_gate_rule_prefix_keys_match_registry() -> None:
    """Refs #9825 AC11 — prefix map covers every builtin gate id."""
    expected = set(GATE_REGISTRY) | set(STEP_BOUND_GATES)
    assert set(BUILTIN_GATE_RULE_PREFIXES) == expected


def test_rule_id_prefixes_declared_in_builtin_map() -> None:
    """Refs #9825 AC12 — gate rule_id literals use declared prefixes."""
    allowed = {prefix for prefixes in BUILTIN_GATE_RULE_PREFIXES.values() for prefix in prefixes}
    roots = [
        REPO_ROOT / "src" / "issuesmith" / "gates",
        REPO_ROOT / "src" / "issuesmith" / "gate_rules",
        REPO_ROOT / "src" / "issuesmith" / "pr_scope.py",
    ]
    missing: list[str] = []
    for root in roots:
        paths = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in paths:
            if "__pycache__" in path.parts:
                continue
            for literal in _rule_id_literals_in_file(path):
                prefix = _rule_id_prefix(literal)
                if prefix and prefix not in allowed:
                    missing.append(f"{path.relative_to(REPO_ROOT)}: {literal!r}")
    assert not missing, "undeclared rule_id prefixes:\n" + "\n".join(missing)


def test_importer_import_gate_removed() -> None:
    """Refs #8372 — importer_import worktree gate removed with Python-default cleanup."""
    from issuesmith.config import ConfigError
    from issuesmith.gates import resolve_gate

    with pytest.raises(ConfigError, match="importer_import"):
        resolve_gate("importer_import")
