"""Unit tests for ScopeCouplingRules (CP1/B1 scope coupling gate, #3520).

Fixture bodies are ASCII-only; section names are configured to English via the
ascii_sections_config fixture where needed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from issuesmith.config import reset_config_cache
from issuesmith.gate_rules.scope_coupling import (
    ScopeCouplingRules,
    check_paths_must_not_exist_contract,
)


@pytest.fixture(autouse=True)
def _clear_config_cache(monkeypatch):
    monkeypatch.delenv("ISSUESMITH_CONFIG", raising=False)
    reset_config_cache()
    yield
    reset_config_cache()


@pytest.fixture()
def ascii_sections_config(tmp_path, monkeypatch):
    """Config with ASCII section names for test fixtures."""
    from issuesmith.config import load_config

    cfg_path = tmp_path / "issuesmith.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"repo": "sumipan/issuesmith"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg_path))
    reset_config_cache()
    return load_config()


class TestAC5RegistryAndGateIntegration:
    """Gate id remains registered for requires chains."""

    def test_gate_registry_contains_scope_coupling(self):
        import issuesmith.gate_rules  # noqa: F401 -- ensures registration
        from issuesmith.gate_registry import GATE_REGISTRY

        assert "scope_coupling" in GATE_REGISTRY
        assert GATE_REGISTRY["scope_coupling"] is ScopeCouplingRules


def test_invalid_body_returns_empty():
    violations = ScopeCouplingRules().check("not a yaml block", [])
    assert violations == []


def test_paths_must_not_exist_contract_ignores_broken_contract(tmp_path: Path):
    """Refs: nexus#8162."""
    body = (
        "## Acceptance Criteria\n\n"
        "```yaml\n"
        ": broken [\n"
        "```\n"
    )
    assert check_paths_must_not_exist_contract(body, tmp_path) == []
